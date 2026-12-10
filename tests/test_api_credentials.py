"""Acceptance: the workspace's model credentials through the API, write-only (I96, I98, I106).

- An admin adds, rotates and removes named credentials; the list shows set, keys and
  updated_at, and no response, audit row, event, database row or captured log holds a value.
- An operator or viewer write is 403, but an operator removes a subscription (byos) credential
  (SY-DEC-033), never an API key; an unknown kind, a malformed name or wrong keys are 422; a
  body over 64 KiB is 413; a project-confined admin or operator is 403.
- Only the installation's credential workspace has credentials: another workspace's admin gets
  404, and with none configured every operation answers 503. Concurrent writes to one slot
  answer one 201 and then 200s, audited in write order. A write answers from the store's own
  write, so nothing after it can lose its audit. A keeper's status is listed. A store that
  cannot be opened answers 503.
"""

from __future__ import annotations

import http.client
import json
import logging
import threading
import urllib.parse
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import auth
from sortyard.secrets.kubernetes import STATUS_LABEL
from tests.api_harness import OTHER_WS, WS, Api, role_binding, running_api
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
        handle.insert(
            "operator",
            {
                "id": "op-other-admin",
                "workspace_id": OTHER_WS,
                "subject": "oidc|other-admin",
                "display_name": "other-admin",
                "state": "active",
            },
        )
        other = role_binding("rb-other-admin", "operator", "op-other-admin", "admin")
        other["workspace_id"] = OTHER_WS
        handle.insert("role_binding", other)
        other_op = role_binding("rb-other-operator", "operator", "op-other-admin", "operator")
        other_op["workspace_id"] = OTHER_WS
        handle.insert("role_binding", other_op)
        confined = role_binding("rb-cred-operator", "operator", "op-cred-admin", "operator")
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
            handle.tokens["other-operator"] = auth.issue_operator_token(
                conn, other_op["id"], on_behalf_of="test-operator"
            ).token
        yield handle


def listed(api: Api, role: str = "viewer") -> dict[str, dict[str, Any]]:
    r = api.ws("GET", "/credentials", role)
    assert r.status == 200, r.body
    return {k["kind"]: k for k in r.body["kinds"]}


def names(api: Api, kind: str) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in listed(api)[kind]["credentials"]}


def rotation(api: Api, rest: str, body: dict[str, Any]) -> dict[str, Any]:
    """A rotation's body (R3): its files and the revision listed with the value it replaces."""
    kind, _, name = rest.removeprefix("/credentials/").rpartition("/")
    return {**body, "revision": names(api, kind)[name]["revision"]}


def pointer(api: Api, slot: str) -> str | None:
    """The value object ``slot`` points at now (R3), None when it holds none."""
    with api.db() as conn:
        row = conn.execute(
            "SELECT pointer FROM sortyard.credential_slot WHERE slot = %s", [slot]
        ).fetchone()
    return None if row is None else row[0]


def stored(api: Api, slot: str) -> str | None:
    """The value ``slot`` holds now: its value object's one file, from the credentials
    namespace (immutable); None when it holds none."""
    import base64

    ref = pointer(api, slot)
    if ref is None:
        return None
    assert api.cluster is not None
    value = api.cluster.credential_values[("secret", ref)]
    assert value["immutable"] is True
    ((_, data),) = value["data"].items()
    return base64.b64decode(data).decode()


def removal(api: Api, rest: str) -> str:
    """``rest`` with the revision a remover read from the listing (R3): the slot's, while it
    holds a value (a removal of one without it is refused, `revision_required`)."""
    slot = rest.split("/credentials/", 1)[1]
    with api.db() as conn:
        row = conn.execute(
            "SELECT revision, pointer FROM sortyard.credential_slot WHERE slot = %s", [slot]
        ).fetchone()
    return f"{rest}?revision={row[0]}" if row is not None and row[1] is not None else rest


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
    assert kinds["byos/claude"]["keys"] == ["CLAUDE_CODE_OAUTH_TOKEN"]

    added = call(
        "PUT", "/credentials/byok/anthropic/team", {"files": {"ANTHROPIC_API_KEY": SECRET}}
    )
    assert added.status == 201, added.body
    assert added.body["set"] is True and added.body["keys"] == ["ANTHROPIC_API_KEY"]
    assert added.body["kind"] == "byok/anthropic" and added.body["name"] == "team"
    assert added.body["updated_by"]["id"] and added.body["status"] is None
    spare = call("PUT", "/credentials/byok/anthropic/spare", {"files": {"ANTHROPIC_API_KEY": "x"}})
    assert spare.status == 201
    login = call(
        "PUT", "/credentials/byos/claude/default", {"files": {"CLAUDE_CODE_OAUTH_TOKEN": LOGIN}}
    )
    assert login.status == 201, login.body
    got = names(api, "byok/anthropic")
    assert sorted(got) == ["spare", "team"]
    assert got["team"]["set"] and got["team"]["updated_at"]
    assert got["team"]["updated_by"] == added.body["updated_by"]

    rotated = call(
        "PUT",
        "/credentials/byok/anthropic/team",
        rotation(
            api, "/credentials/byok/anthropic/team", {"files": {"ANTHROPIC_API_KEY": ROTATED}}
        ),
    )
    assert rotated.status == 200, rotated.body
    # The team's slot points at a new value object holding the new value; the spare is
    # untouched.
    assert api.cluster is not None
    assert stored(api, "byok/anthropic/team") == ROTATED
    assert stored(api, "byok/anthropic/spare") == "x"

    assert call("DELETE", removal(api, "/credentials/byok/anthropic/spare")).status == 204
    assert sorted(names(api, "byok/anthropic")) == ["team"]
    assert call("DELETE", removal(api, "/credentials/byok/anthropic/spare")).status == 404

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
        assert (
            api.ws("DELETE", removal(api, "/credentials/byok/openai/default"), role).status == 403
        )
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
    assert api.ws("DELETE", removal(api, "/credentials/byok/gemini/default"), "admin").status == 422
    # A typed name is slugified, not refused: it is stored under its slug.
    r = api.ws("PUT", "/credentials/byok/openai/Upper", "admin", body)
    assert r.status == 201 and r.body["name"] == "upper", r.body
    r = api.ws("PUT", "/credentials/byok/openai/-dash", "admin", body)
    assert r.status == 201 and r.body["name"] == "dash", r.body
    # A name that is already a stored name is stored as itself, never collapsed.
    r = api.ws("PUT", "/credentials/byok/openai/team--blue", "admin", body)
    assert r.status == 201 and r.body["name"] == "team--blue", r.body
    assert "default" not in names(api, "byok/openai")


@requires_postgres
def test_an_operator_removes_a_subscription_but_never_an_api_key(api: Api) -> None:
    login = {"files": {"auth.json": "{}"}}
    key = {"files": {"OPENAI_API_KEY": SECRET}}
    assert api.ws("PUT", "/credentials/byos/codex/op-gone", "admin", login).status == 201
    assert api.ws("PUT", "/credentials/byok/openai/op-kept", "admin", key).status == 201
    # Neither an operator nor a project-confined token writes one.
    assert api.ws("PUT", "/credentials/byos/codex/op-new", "operator", login).status == 403
    # An API key is an admin's to remove: refused to an operator before it is looked up.
    for slot in ("/credentials/byok/openai/op-kept", "/credentials/byok/openai/not-set"):
        refused = api.ws("DELETE", slot, "operator")
        assert refused.status == 403 and refused.body["reason_code"] == "role", refused.body
    assert "op-kept" in names(api, "byok/openai")
    # A viewer and a project-confined operator remove nothing.
    assert api.ws("DELETE", removal(api, "/credentials/byos/codex/op-gone"), "viewer").status == 403
    confined = api.call(
        "DELETE",
        f"/v1/workspaces/{WS}/credentials/byos/codex/op-gone",
        token=api.tokens["project-operator"],
    )
    assert confined.status == 403 and confined.body["reason_code"] == "project_scope"
    assert "op-gone" in names(api, "byos/codex")
    # A workspace-wide operator removes a subscription, audited with its actor.
    assert (
        api.ws("DELETE", removal(api, "/credentials/byos/codex/op-gone"), "operator").status == 204
    )
    assert "op-gone" not in names(api, "byos/codex")
    removed = audited(api, "byos/codex/op-gone")[-1]
    assert removed["action"] == "delete" and removed["before"] == {"keys": ["auth.json"]}
    assert removed["actor"]["id"]
    assert (
        api.ws("DELETE", removal(api, "/credentials/byos/codex/op-gone"), "operator").status == 404
    )
    assert api.ws("DELETE", removal(api, "/credentials/byok/openai/op-kept"), "admin").status == 204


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
    assert api.ws("DELETE", removal(api, "/credentials/byos/codex/big"), "admin").status == 204


def audited(api: Api, slot: str) -> list[dict[str, Any]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'credential'"
            " AND doc -> 'object' ->> 'id' = %s ORDER BY doc ->> 'ts'",
            [slot],
        ).fetchall()
    return [row[0] for row in rows]


@requires_postgres
def test_another_workspace_has_no_credentials_here(api: Api) -> None:
    body = {"files": {"OPENAI_API_KEY": SECRET}}
    assert api.ws("PUT", "/credentials/byok/openai/mine", "admin", body).status == 201
    base = f"/v1/workspaces/{OTHER_WS}/credentials"
    token = api.tokens["other-admin"]
    for method, rest, sent in (
        ("GET", "", None),
        ("PUT", "/byok/openai/mine", body),
        ("DELETE", "/byok/openai/mine", None),
    ):
        r = api.call(method, base + rest, token=token, body=sent)
        assert r.status == 404, (method, r.body)
        assert SECRET not in json.dumps(r.body)
    # Another workspace's operator: an API key is refused by role before the workspace is
    # looked at (SY-DEC-033); a subscription is 404 there, as for its admin.
    other_op = api.tokens["other-operator"]
    refused = api.call("DELETE", base + "/byok/openai/mine", token=other_op)
    assert refused.status == 403 and refused.body["reason_code"] == "role", refused.body
    assert api.call("DELETE", base + "/byos/codex/mine", token=other_op).status == 404
    assert "mine" in names(api, "byok/openai")
    assert api.ws("DELETE", removal(api, "/credentials/byok/openai/mine"), "admin").status == 204


@requires_postgres
def test_a_value_sent_as_a_property_name_is_never_echoed(api: Api) -> None:
    dummy = "sk-DUMMY-as-a-property-name"
    bads: list[dict[str, Any]] = [
        {dummy: "x"},
        {"files": {"OPENAI_API_KEY": "x"}, dummy: 1},
        {dummy: {}},
    ]
    for bad in bads:
        r = api.ws("PUT", "/credentials/byok/openai/default", "admin", bad)
        assert r.status == 422, r.body
        assert dummy not in json.dumps(r.body)
    r = api.ws("PUT", "/credentials/byok/openai/default", "admin", {"files": {dummy: "x"}})
    assert r.status == 422 and dummy not in json.dumps(r.body)


@requires_postgres
def test_concurrent_writes_to_one_slot_add_once_and_refuse_the_rest_without_a_revision(
    api: Api,
) -> None:
    slot, rest = "byok/openai/race", "/credentials/byok/openai/race"
    count = 4
    barrier = threading.Barrier(count)
    answers: list[Any] = []

    def put(i: int) -> None:
        barrier.wait()
        r = api.ws("PUT", rest, "admin", {"files": {"OPENAI_API_KEY": f"race-{i}"}})
        answers.append(r)

    threads = [threading.Thread(target=put, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # One adds it; each other, finding it set once the first wrote, gave no revision read with
    # its value and is refused (R3): no writer of a set value takes the revision afresh.
    assert sorted(r.status for r in answers) == [201, 409, 409, 409]
    assert {r.body["reason_code"] for r in answers if r.status == 409} == {"revision_required"}
    entries = audited(api, slot)
    assert [e["action"] for e in entries] == ["create"]
    assert names(api, "byok/openai")["race"]["updated_by"] == entries[-1]["actor"]
    assert api.ws("DELETE", removal(api, rest), "admin").status == 204


@requires_postgres
def test_a_write_answers_from_the_store_write_and_a_keepers_status_is_listed(api: Api) -> None:
    assert api.cluster is not None
    since = len(api.cluster.exchanges)
    r = api.ws("PUT", "/credentials/byos/codex/kept", "admin", {"files": {"auth.json": "{}"}})
    assert r.status == 201 and r.body["updated_at"] and r.body["status"] is None
    # The write made one new Secret, the value's own, in the credentials namespace (R3), and
    # modified none; every other look was at metadata only.
    made = api.cluster.exchanges[since:]
    (create,) = [e for e in made if e.method != "GET"]
    assert (create.method, create.operation) == ("POST", "createCoreV1NamespacedSecret")
    assert "/namespaces/sortyard-credentials/" in create.path
    assert create.request["immutable"] is True
    ref = pointer(api, "byos/codex/kept")
    assert ref is not None and create.request["metadata"]["name"] == ref
    assert api.cluster.secret_data_reads == 0 and api.cluster.secret_data_answers == 0
    value = api.cluster.credential_values[("secret", ref)]
    value["metadata"]["labels"][STATUS_LABEL] = "expired"  # as a keeper reports it
    assert names(api, "byos/codex")["kept"]["status"] == "expired"
    rotated = api.ws(
        "PUT",
        "/credentials/byos/codex/kept",
        "admin",
        rotation(api, "/credentials/byos/codex/kept", {"files": {"auth.json": "1"}}),
    )
    assert rotated.status == 200 and rotated.body["status"] is None
    assert [e["action"] for e in audited(api, "byos/codex/kept")] == ["create", "update"]
    assert api.ws("DELETE", removal(api, "/credentials/byos/codex/kept"), "admin").status == 204


CODEX_SIGN_IN = "/credentials/byos/codex/sign-in"
CLAUDE_SIGN_IN = "/credentials/byos/claude/sign-in"


@requires_postgres
def test_a_store_that_cannot_be_opened_answers_503() -> None:
    """The credential operations, the subscriptions list and the Codex sign-in answer 503 when
    the store cannot be opened; a deployment whose chart names no kernel.signIn.image opens no
    Claude sign-in channel, and says that, store or no store."""
    for handle in running_api(credentials=False, claude=False):
        r = handle.ws("POST", CODEX_SIGN_IN, "admin", {"name": "default"})
        assert r.status == 503 and r.body["reason_code"] == "credential_store", r.body
        assert handle.ws("GET", "/subscriptions", "viewer").status == 503
        r = handle.ws("POST", CLAUDE_SIGN_IN, "admin", {})
        assert r.status == 503 and r.body["reason_code"] == "sign_in_unavailable", r.body
        for method, rest, body in (
            ("GET", "/credentials", None),
            ("PUT", "/credentials/byok/openai/x", {"files": {"OPENAI_API_KEY": SECRET}}),
            ("DELETE", "/credentials/byok/openai/x", None),
        ):
            r = handle.ws(method, rest, "admin", body)
            assert r.status == 503, (method, r.body)
            assert SECRET not in json.dumps(r.body)
        with handle.db() as conn:
            found = conn.execute(
                "SELECT count(*) FROM sortyard.audit_log"
                " WHERE doc -> 'object' ->> 'kind' = 'credential'"
            ).fetchone()
        assert found is not None and found[0] == 0


@requires_postgres
def test_without_a_credential_workspace_every_operation_answers_503() -> None:
    """Nothing is shared by default: the installation's credentials belong to no workspace."""
    for handle in running_api(credential_workspace=None):
        r = handle.ws("POST", CODEX_SIGN_IN, "admin", {"name": "default"})
        assert r.status == 503 and r.body["reason_code"] == "credential_workspace", r.body
        listed = handle.ws("GET", "/subscriptions", "viewer")
        assert listed.status == 503 and listed.body["reason_code"] == "credential_workspace"
        for method, rest, body in (
            ("GET", "/credentials", None),
            ("PUT", "/credentials/byok/openai/x", {"files": {"OPENAI_API_KEY": SECRET}}),
            ("DELETE", "/credentials/byok/openai/x", None),
        ):
            r = handle.ws(method, rest, "admin", body)
            assert r.status == 503, (method, r.body)
            assert r.body["reason_code"] == "credential_workspace"
        # An operator's API-key removal is refused by role first (SY-DEC-033); its
        # subscription removal answers 503 like the rest.
        refused = handle.ws("DELETE", "/credentials/byok/openai/x", "operator")
        assert refused.status == 403 and refused.body["reason_code"] == "role", refused.body
        assert handle.ws("DELETE", "/credentials/byos/codex/x", "operator").status == 503
        assert handle.cluster is not None and not [
            e for e in handle.cluster.exchanges if e.method == "PATCH"
        ]


@requires_postgres
def test_the_list_reports_each_credentials_capacity_and_a_rotation_clears_it(api: Api) -> None:
    """SY-DEC-031: a credential a Job ran out of quota on is `exhausted` until its reset; one
    rotated since, or whose reset passed, is `ok`. Still no value."""
    from datetime import UTC, datetime, timedelta

    from sortyard.secrets.capacity import EXHAUST, marker_of

    rest = "/credentials/byok/openai/quota"
    body = {"files": {"OPENAI_API_KEY": SECRET}}
    assert api.ws("PUT", rest, "admin", body).status == 201
    listed = names(api, "byok/openai")["quota"]
    assert listed["capacity"] == {"state": "ok", "until": None}
    assert api.cluster is not None
    from sortyard.lane.jobs import KubeJobs
    from sortyard.secrets.kubernetes import KubernetesCredentialStore

    cluster = api.cluster
    client = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    from sortyard.secrets.revision import Slots

    (found,) = [
        f
        for f in Slots(KubernetesCredentialStore(client), api.db).list("byok/openai")
        if f["name"] == "quota"
    ]
    until = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=2)
    with api.db() as conn:  # as the kernel marks it after a Job's capacity outcome
        conn.execute(EXHAUST, ["byok/openai/quota", marker_of(found), until])
    exhausted = names(api, "byok/openai")["quota"]["capacity"]
    assert exhausted["state"] == "exhausted"
    assert datetime.fromisoformat(exhausted["until"]) == until
    # A reset that has passed is ok again.
    with api.db() as conn:
        conn.execute(EXHAUST, ["byok/openai/quota", marker_of(found), until - timedelta(hours=3)])
    assert names(api, "byok/openai")["quota"]["capacity"]["state"] == "ok"
    with api.db() as conn:
        conn.execute(EXHAUST, ["byok/openai/quota", marker_of(found), until])
    # A rotation is a new credential, even within the same second: no longer out of quota.
    rotated = api.ws(
        "PUT", rest, "admin", rotation(api, rest, {"files": {"OPENAI_API_KEY": ROTATED}})
    )
    assert rotated.status == 200 and rotated.body["capacity"] == {"state": "ok", "until": None}
    assert names(api, "byok/openai")["quota"]["capacity"] == {"state": "ok", "until": None}
    assert SECRET not in json.dumps(api.ws("GET", "/credentials", "viewer").body)
    assert api.ws("DELETE", removal(api, rest), "admin").status == 204
    # A subscription's capacity is in Settings > Subscriptions' list too.
    login = "/credentials/byos/claude/main"
    assert (
        api.ws("PUT", login, "admin", {"files": {"CLAUDE_CODE_OAUTH_TOKEN": SECRET}}).status == 201
    )
    (found,) = [
        f
        for f in Slots(KubernetesCredentialStore(client), api.db).list("byos/claude")
        if f["name"] == "main"
    ]
    with api.db() as conn:
        conn.execute(EXHAUST, ["byos/claude/main", marker_of(found), until])

    def subscription() -> dict[str, Any]:
        listed = api.ws("GET", "/subscriptions", "admin")
        assert listed.status == 200, listed.body
        (claude,) = [p for p in listed.body["items"] if p["provider"] == "claude"]
        (main,) = [c for c in claude["credentials"] if c["name"] == "main"]
        return dict(main["capacity"])

    assert subscription()["state"] == "exhausted"
    assert datetime.fromisoformat(subscription()["until"]) == until
    assert (
        api.ws(
            "PUT",
            login,
            "admin",
            rotation(api, login, {"files": {"CLAUDE_CODE_OAUTH_TOKEN": ROTATED}}),
        ).status
        == 200
    )
    assert subscription() == {"state": "ok", "until": None}


def _store_raw(api: Api, kind: str, name: str, value: bytes) -> None:
    """A value written to the store directly, as a sign-in Job or an earlier version of
    Sortyard writes it: no registry row with it."""
    from sortyard.lane.jobs import KubeJobs
    from sortyard.secrets.kubernetes import KubernetesCredentialStore
    from sortyard.secrets.slots import keys_of

    cluster = api.cluster
    assert cluster is not None
    client = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    (file,) = keys_of(kind)
    from tests.fences import Planted

    # The slot moved to it in the database, as that writer's own write did (R3).
    Planted(KubernetesCredentialStore(client), api.db).put(f"{kind}/{name}", {file: value})


def _registered(api: Api, slot: str) -> list[tuple[Any, ...]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT id, workspace_id, scope, provider, kind FROM sortyard.model_credential"
            " WHERE id = %s",
            [slot],
        ).fetchall()
    return [tuple(r) for r in rows]


@requires_postgres
def test_personal_credentials_are_not_the_workspaces_and_shared_ones_are_registered(
    api: Api,
) -> None:
    """SY-DEC-028 (3): a personal credential (the registry's) is its owner's alone, so the
    workspace's operations (the credential API, both subscription sign-ins, the subscription
    list) neither list nor reach it; a shared one written here is the resolver's workspace
    credential (sortyard.credential_precedence)."""
    from sortyard import principals
    from sortyard.secrets.slots import personal_name

    with api.db() as conn:
        pid = principals.ensure_principal(conn, "https://idp.test/", "alice-personal")
        principals.add_member(conn, WS, pid, "member", actor={"kind": "system", "id": "t"})
        mine = personal_name(WS, pid, "mine")
        for kind, provider in (("byos/claude", "claude"), ("byos/codex", "codex")):
            conn.execute(
                "INSERT INTO sortyard.model_credential"
                " (id, workspace_id, scope, owner_id, provider, kind, name, slot)"
                " VALUES (%s, %s, 'personal', %s, %s, 'subscription', 'mine', %s)",
                [f"{kind}/{mine}", WS, pid, provider, f"{kind}/{mine}"],
            )
    _store_raw(api, "byos/claude", mine, b"personal")
    _store_raw(api, "byos/codex", mine, b"{}")
    assert mine not in names(api, "byos/claude")
    token = {"files": {"CLAUDE_CODE_OAUTH_TOKEN": "x"}}
    r = api.ws("PUT", f"/credentials/byos/claude/{mine}", "admin", token)
    assert (r.status, r.body["reason_code"]) == (422, "credential_slot"), r.body
    # Removal answers as for an empty slot: whether a personal value is stored is not told.
    stored = api.ws("DELETE", removal(api, f"/credentials/byos/claude/{mine}"), "admin")
    empty = api.ws("DELETE", removal(api, "/credentials/byos/claude/p-0123abcd-none"), "admin")
    assert stored.status == empty.status == 404, stored.body
    assert stored.body["reason_code"] == empty.body["reason_code"]
    # Neither sign-in writes it, and the subscription list does not show it.
    for provider in ("codex", "claude"):
        r = api.ws("POST", f"/credentials/byos/{provider}/sign-in", "admin", {"name": mine})
        assert (r.status, r.body["reason_code"]) == (422, "credential_slot"), r.body
    subs = api.ws("GET", "/subscriptions", "admin")
    assert subs.status == 200, subs.body
    shown = {c["name"] for p in subs.body["items"] for c in p["credentials"]}
    assert mine not in shown

    assert api.ws("PUT", "/credentials/byos/claude/shared-one", "admin", token).status == 201
    assert _registered(api, "byos/claude/shared-one") == [
        ("byos/claude/shared-one", WS, "workspace", "claude", "subscription")
    ]
    assert (
        api.ws(
            "PUT",
            "/credentials/byos/claude/shared-one",
            "admin",
            rotation(api, "/credentials/byos/claude/shared-one", token),
        ).status
        == 200
    )
    assert len(_registered(api, "byos/claude/shared-one")) == 1
    assert (
        api.ws("DELETE", removal(api, "/credentials/byos/claude/shared-one"), "admin").status == 204
    )
    assert _registered(api, "byos/claude/shared-one") == []


@requires_postgres
def test_a_shared_credential_stored_under_a_personal_shape_stays_the_workspaces(
    api: Api,
) -> None:
    """A shared name of the personal shape stored before the reservation is still listed,
    rotated, removed and registered as the workspace's; a new one of that shape is refused.
    What the store holds outside the registry (a sign-in Job's write) is registered by a
    listing."""
    legacy = "p-0123abcd-team"
    _store_raw(api, "byos/claude", legacy, b"legacy")
    _store_raw(api, "byos/claude", "signed-in-elsewhere", b"signed")
    assert legacy in names(api, "byos/claude")
    for slot in (f"byos/claude/{legacy}", "byos/claude/signed-in-elsewhere"):
        assert [r[2] for r in _registered(api, slot)] == ["workspace"]
    subs = api.ws("GET", "/subscriptions", "admin")
    assert legacy in {c["name"] for p in subs.body["items"] for c in p["credentials"]}
    token = {"files": {"CLAUDE_CODE_OAUTH_TOKEN": "x"}}
    assert (
        api.ws(
            "PUT",
            f"/credentials/byos/claude/{legacy}",
            "admin",
            rotation(api, f"/credentials/byos/claude/{legacy}", token),
        ).status
        == 200
    )
    assert (
        api.ws("DELETE", removal(api, f"/credentials/byos/claude/{legacy}"), "admin").status == 204
    )
    assert _registered(api, f"byos/claude/{legacy}") == []
    r = api.ws("PUT", "/credentials/byos/claude/p-89abcdef-new", "admin", token)
    assert (r.status, r.body["reason_code"]) == (422, "credential_slot"), r.body
    assert (
        api.ws(
            "DELETE", removal(api, "/credentials/byos/claude/signed-in-elsewhere"), "admin"
        ).status
        == 204
    )


@requires_postgres
def test_a_shared_credential_registered_to_another_workspace_is_not_removed_here(
    api: Api,
) -> None:
    """A backing store reused after the credential workspace changed: a value registered as
    another workspace's shared credential is not this workspace's to rotate or remove."""
    slot = "byos/claude/theirs"
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.model_credential"
            " (id, workspace_id, scope, owner_id, provider, kind, name, slot)"
            " VALUES (%s, %s, 'workspace', NULL, 'claude', 'subscription', 'theirs', %s)",
            [slot, OTHER_WS, slot],
        )
    _store_raw(api, "byos/claude", "theirs", b"theirs")
    token = {"files": {"CLAUDE_CODE_OAUTH_TOKEN": "x"}}
    r = api.ws("PUT", f"/credentials/{slot}", "admin", token)
    assert (r.status, r.body["reason_code"]) == (422, "credential_slot"), r.body
    # Removal answers as for an empty slot.
    r = api.ws("DELETE", removal(api, f"/credentials/{slot}"), "admin")
    assert (r.status, r.body["reason_code"]) == (404, "not_found"), r.body
    assert _registered(api, slot) == [(slot, OTHER_WS, "workspace", "claude", "subscription")]
    # Nor does either listing show it, nor a sign-in reach it.
    assert "theirs" not in names(api, "byos/claude")
    subs = api.ws("GET", "/subscriptions", "admin")
    assert subs.status == 200, subs.body
    assert "theirs" not in {c["name"] for p in subs.body["items"] for c in p["credentials"]}
    r = api.ws("POST", "/credentials/byos/claude/sign-in", "admin", {"name": "theirs"})
    assert (r.status, r.body["reason_code"]) == (422, "credential_slot"), r.body
    assert _registered(api, slot) == [(slot, OTHER_WS, "workspace", "claude", "subscription")]


@requires_postgres
def test_a_sign_in_never_takes_a_personal_credentials_name_shape(api: Api) -> None:
    """Every personal credential's slot has the reserved shape, registered yet or not (one
    being added): neither sign-in starts under such a name, so neither completes there."""
    for provider in ("codex", "claude"):
        r = api.ws(
            "POST", f"/credentials/byos/{provider}/sign-in", "admin", {"name": "p-0123abcd-mine"}
        )
        assert (r.status, r.body["reason_code"]) == (422, "credential_slot"), r.body


def _pending(api: Api, slot: str) -> Any:
    with api.db() as conn:
        row = conn.execute(
            "SELECT pending FROM sortyard.model_credential WHERE id = %s", [slot]
        ).fetchone()
    return None if row is None else row[0]


@requires_postgres
def test_a_new_shared_write_rolled_back_after_the_store_write_stays_the_workspaces(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slot's owner commits before the value is published: a database failure after the
    store write rolls the request back whole, the write's compare-and-set with it (R3: the
    slot moves with its audit, or not at all), so the slot holds no value and its object is
    left to the collector; the reservation stays the workspace's (pending), so another
    workspace never registers or writes it, and a retry writes it."""
    import psycopg

    from sortyard.api import credentials as api_credentials

    slot = "byos/claude/rolled-back"

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise psycopg.OperationalError("forced failure after the store write")

    made = len(api.cluster.credential_values) if api.cluster is not None else 0
    with monkeypatch.context() as patched:
        patched.setattr(api_credentials, "_entry", fail)
        token = {"files": {"CLAUDE_CODE_OAUTH_TOKEN": "x"}}
        r = api.ws("PUT", f"/credentials/{slot}", "admin", token)
    assert r.status == 500, r.body
    assert api.cluster is not None
    assert stored(api, slot) is None
    # The value object it made is recorded, pending: the collector deletes it.
    assert len(api.cluster.credential_values) == made + 1
    with api.db() as conn:
        states = conn.execute(
            "SELECT state FROM sortyard.credential_value WHERE slot = %s", [slot]
        ).fetchall()
    assert [s for (s,) in states] == ["pending"]
    assert audited(api, slot) == []  # the request's own records rolled back
    assert _pending(api, slot) is True
    assert _registered(api, slot) == [(slot, WS, "workspace", "claude", "subscription")]
    # A retry writes it (nothing was written there).
    assert api.ws("PUT", f"/credentials/{slot}", "admin", token).status == 201
    assert stored(api, slot) == "x"
    assert _pending(api, slot) is False
    assert "rolled-back" in names(api, "byos/claude")
    assert api.ws("DELETE", removal(api, f"/credentials/{slot}"), "admin").status == 204
    assert _registered(api, slot) == []
