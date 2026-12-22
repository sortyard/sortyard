"""Contract tests: spec/openapi.json run against the implementation.

- Static: every operation the API service routes is an operation of the spec with the same
  method, path, roles (``x-sortyard-roles``) and capability, and every spec operation it does
  not route is marked ``x-sortyard-status: design``; the Phase 1 surface (tasks, lanes,
  policy read paths, decision-log read) is all routed.
- Live: every routed operation is called by every role. A role outside the operation's
  ``x-sortyard-roles`` gets 403; a role inside never gets 401/403 (its token scoped to the
  target). Every response's status is one the spec declares for the operation and its body
  validates against the spec's response schema (the §3 JSON Schemas, by ``$ref``).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import pathlib
from collections.abc import Iterator
from importlib import metadata
from typing import Any

import jsonschema  # type: ignore[import-untyped]
import pytest
from psycopg.types.json import Jsonb
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from sortyard import principals
from sortyard.api import auth, connections, permissions
from sortyard.auth.ports import Assertion, Principal, SecondFactor
from sortyard.console import views
from sortyard.kernel import states
from sortyard.services.claude_signin import CHANNEL, PREFIX
from tests.api_harness import WS, Api, Response, running_api, task
from tests.pg import requires_postgres

SPEC = pathlib.Path(__file__).resolve().parent.parent / "spec"
OPENAPI = json.loads((SPEC / "openapi.json").read_text())
OPENAPI_ID = "https://sortyard.ai/spec/openapi.json"
# Every operation method of an OpenAPI 3.1 Path Item Object.
METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
PROBLEM = "application/problem+json"
ROLES = [
    "admin",
    "operator",
    "viewer",
    "filer",
    "conductor",
    "build-worker",
    "sensor",
    "grooming-agent",
    "notifier",
]

# The Phase 1 surface this task delivers (tasks, lanes, policy read paths, decision-log read),
# plus the operations the §7 matrix names.
PHASE_1 = {
    "listTasks", "createTask", "getTask", "updateTask", "markTaskReady", "claimTask",
    "advanceTask", "handBackTask", "blockTask", "unblockTask", "cancelTask", "requeueTask",
    "listTaskDecisionLog",
    "listLanes", "createLane", "getLane", "updateLane", "deleteLane",
    "listPolicies", "getPolicy", "listPolicyVersions", "getPolicyVersion",
    "listPrioritizationPolicies", "getPrioritizationPolicy",
    "listPrioritizationPolicyVersions", "getPrioritizationPolicyVersion",
    "listSequencingPolicies", "getSequencingPolicy",
    "listSequencingPolicyVersions", "getSequencingPolicyVersion",
    "listDecisionLog", "getDecisionLogEntry",
    "createPolicy", "proposePolicyVersion", "answerDecision",
    "getStageRunContextPacket", "submitStageRunResult", "createAlert", "instructIntegrator",
    "issueServiceAccountToken",
}  # fmt: skip


def spec_operations() -> dict[str, tuple[str, str, dict[str, Any]]]:
    return {
        op["operationId"]: (method.upper(), path, op)
        for path, item in OPENAPI["paths"].items()
        for method, op in item.items()
        if method in METHODS
    }


SPEC_OPS = spec_operations()


def registry() -> Registry[Any]:
    resources = [
        (json.loads(p.read_text())["$id"], json.loads(p.read_text()))
        for p in sorted(SPEC.glob("*.schema.json"))
    ]
    resources.append((OPENAPI_ID, OPENAPI))
    return Registry().with_resources(
        (uri, DRAFT202012.create_resource(doc)) for uri, doc in resources
    )


REGISTRY = registry()


def pointer(*parts: str) -> str:
    return "/".join(p.replace("~", "~0").replace("/", "~1") for p in parts)


def check_response(op_id: str, r: Response) -> None:
    """The status is declared for the operation, and the body matches its schema."""
    method, path, op = SPEC_OPS[op_id]
    assert str(r.status) in op["responses"], f"{op_id}: undeclared status {r.status} {r.body}"
    declared = op["responses"][str(r.status)]
    base = f"{OPENAPI_ID}#/paths/{pointer(path, method.lower(), 'responses', str(r.status))}"
    if "$ref" in declared:
        base = f"{OPENAPI_ID}{declared['$ref']}"
        declared = OPENAPI["components"]["responses"][declared["$ref"].rsplit("/", 1)[1]]
    content = declared.get("content")
    if not content:
        assert r.body is None, f"{op_id}: {r.status} declares no body"
        return
    (media,) = content
    ctype = r.headers.get("Content-Type", "")
    assert ctype == media, f"{op_id}: {r.status} Content-Type {ctype!r}, spec says {media!r}"
    schema = {"$ref": f"{base}/{pointer('content', media, 'schema')}"}
    jsonschema.Draft202012Validator(schema, registry=REGISTRY).validate(r.body)


# --- static ------------------------------------------------------------------------------


def test_every_routed_operation_is_the_spec_operation() -> None:
    for op in permissions.OPERATIONS.values():
        assert op.operation_id in SPEC_OPS, op.operation_id
        method, path, spec_op = SPEC_OPS[op.operation_id]
        assert (op.method, op.path) == (method, path), op.operation_id
        assert op.roles == frozenset(spec_op["x-sortyard-roles"]), op.operation_id
        assert op.capability == spec_op.get("x-sortyard-capability"), op.operation_id


def test_the_implemented_set_is_the_spec_s_unmarked_operations() -> None:
    """SY-DEC-036 item 11: the matrix routes exactly the operations the spec does not mark
    ``x-sortyard-status: design``; a design-marked operation is not routed."""
    unmarked = {i for i, (_, _, op) in SPEC_OPS.items() if "x-sortyard-status" not in op}
    marked = {i for i, (_, _, op) in SPEC_OPS.items() if op.get("x-sortyard-status") == "design"}
    assert unmarked | marked == set(SPEC_OPS), "x-sortyard-status is design or absent"
    implemented = set(permissions.OPERATIONS)
    assert sorted(unmarked - implemented) == [], "declared, not implemented, not marked design"
    assert sorted(implemented & marked) == [], "implemented, yet marked design"
    assert implemented == unmarked


def test_get_item_throughput_is_in_the_spec_and_the_permission_table() -> None:
    """CASE 6 (sy-api-throughput): getItemThroughput is a spec operation and a routed one, for
    admin, operator, viewer and conductor."""
    roles = {"admin", "operator", "viewer", "conductor"}
    method, path, op = SPEC_OPS["getItemThroughput"]
    assert (method, path) == ("GET", "/v1/workspaces/{workspace_id}/item-throughput")
    assert set(op["x-sortyard-roles"]) == roles
    assert "x-sortyard-status" not in op
    assert {p["name"] for p in op["parameters"]} == {"project_id", "days"}
    routed = permissions.OPERATIONS["getItemThroughput"]
    assert (routed.method, routed.path, set(routed.roles)) == (method, path, roles)
    # listThroughputWindows is left as it is: specified, not built.
    assert SPEC_OPS["listThroughputWindows"][2]["x-sortyard-status"] == "design"


def test_the_phase_1_surface_is_routed() -> None:
    assert set(permissions.OPERATIONS) >= PHASE_1


def test_required_request_bodies_are_the_spec_s() -> None:
    from sortyard.api import routing

    required = {
        op_id
        for op_id in permissions.OPERATIONS
        if SPEC_OPS[op_id][2].get("requestBody", {}).get("required")
    }
    assert required == routing._BODY_REQUIRED


def test_the_response_check_rejects_what_the_spec_does_not_allow() -> None:
    task_doc = task("task-x")
    check_response("getTask", Response(200, task_doc, {"Content-Type": "application/json"}))
    with pytest.raises(jsonschema.ValidationError):
        bad = {**task_doc, "state": "nonsense"}
        check_response("getTask", Response(200, bad, {"Content-Type": "application/json"}))
    with pytest.raises(AssertionError):
        check_response("getTask", Response(418, None))
    with pytest.raises(jsonschema.ValidationError):
        check_response("getTask", Response(403, {"title": "x"}, {"Content-Type": PROBLEM}))


def test_seed_documents_are_schema_valid() -> None:
    from tests.api_harness import seed_rows

    for table, doc in seed_rows():
        stem = table.replace("_", "-")
        uri = f"https://sortyard.ai/spec/{stem}.schema.json"
        jsonschema.Draft202012Validator({"$ref": uri}, registry=REGISTRY).validate(doc)


# --- live ---------------------------------------------------------------------------------


#: The admin's, the operator's and the viewer's signed-in sessions (the api fixture's).
SESSIONS: dict[str, str] = {}
#: The view request getViewRequest reads (sy-api-view-requests-v2).
VIEW_REQUEST = "vr-" + "0" * 32
#: The operations only a person's signed-in session reaches (sortyard.api.notify._person,
#: sortyard.api.members._caller).
PERSON_OPS = frozenset(
    {
        "listNotifyChannels",
        "startAddressBinding",
        "redeemBindingLink",
        "acceptAddressBinding",
        "listAddressBindings",
        "removeAddressBinding",
        "getNotifyPreferences",
        "setNotifyPreferences",
        # sortyard.api.members._caller: a change of a member is a person's own session's.
        "changeMemberRole",
        "removeMember",
    }
)


@contextlib.contextmanager
def as_person(api: Api, op_id: str) -> Iterator[None]:
    """For a person-only operation, the person roles' calls go by their sessions."""
    if op_id not in PERSON_OPS:
        yield
        return
    held = dict(api.tokens)
    api.tokens.update(SESSIONS)
    try:
        yield
    finally:
        api.tokens.clear()
        api.tokens.update(held)


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for running in running_api():
        # The admin's and the operator's tokens name workspace members (SY-DEC-028 (2)): a
        # personal credential's operations are a member's own.
        with running.db() as conn:
            for role, member_role in (
                ("admin", "admin"),
                ("operator", "member"),
                ("viewer", "viewer"),
            ):
                principal = f"op-{role}"
                conn.execute(
                    "INSERT INTO sortyard.principal (id, issuer, subject) VALUES (%s, %s, %s)",
                    [principal, "https://idp.test/", principal],
                )
                conn.execute(
                    "INSERT INTO sortyard.workspace_member (workspace_id, principal_id, role)"
                    " VALUES (%s, %s, %s)",
                    [WS, principal, member_role],
                )
                # Their signed-in sessions: a person's notify operations take no operator token.
                now = dt.datetime.now(dt.UTC)
                SESSIONS[role] = principals.start_session(
                    conn,
                    WS,
                    Assertion(
                        principal=Principal(issuer="https://idp.test/", subject=principal),
                        second_factor=SecondFactor(
                            asserted=True, method="otp", at=now, source="claim"
                        ),
                        issued_at=now,
                        expires_at=now + dt.timedelta(hours=4),
                    ),
                ).token
            # A member the scenario's admin changes the role of, then removes.
            conn.execute(
                "INSERT INTO sortyard.principal (id, issuer, subject) VALUES (%s, %s, %s)",
                ["op-member-target", "https://idp.test/", "op-member-target"],
            )
            conn.execute(
                "INSERT INTO sortyard.workspace_member (workspace_id, principal_id, role)"
                " VALUES (%s, %s, 'viewer')",
                [WS, "op-member-target"],
            )
        # A sensor token of its own, for the scenario's admin to revoke (revokeToken).
        with running.db() as conn:
            conn.execute(
                "INSERT INTO sortyard.api_token (id, token_sha256, workspace_id,"
                " role_binding_id, principal, role, capabilities, project_id, expires_at)"
                " SELECT 'tok-contract', %s, workspace_id, id, doc -> 'principal', 'sensor',"
                " %s, 'proj-a', now() + interval '1 hour' FROM sortyard.role_binding"
                " WHERE id = 'rb-sensor'",
                [auth.hash_token("sy_contract"), sorted(permissions.capabilities("sensor"))],
            )
        # An eval and a recorded run of it, for the eval reads (sy-eval-runner-v2): a run is
        # recorded by the Eval Runner, never through the API.
        running.insert("eval", {**BODIES["createEval"], "id": "eval-1"})
        running.insert(
            "eval_run",
            {
                "id": "er-1",
                "workspace_id": WS,
                "eval": {"id": "eval-1", "version": "1.0.0"},
                "subject_ref": "item-1",
                "verdict": "absent",
                "evidence": [],
                "absent_reason": "not-ended",
                "ran_at": "2026-12-14T00:00:00Z",
            },
        )
        # A filed view request, for getViewRequest (sy-api-view-requests-v2).
        with running.db() as conn:
            conn.execute(
                "INSERT INTO sortyard.console_view_request"
                " (workspace_id, id, prompt, state, requested_by)"
                " VALUES (%s, %s, 'A board', 'pending', %s)",
                [WS, VIEW_REQUEST, Jsonb({"kind": "operator", "id": "op-operator"})],
            )
        yield running


def target(op_id: str, role: str = "admin") -> tuple[str, Any]:
    """A request for ``op_id`` aimed at objects every role's token is scoped to."""
    _, path, _ = SPEC_OPS[op_id]
    ids = {
        "workspace_id": WS,
        "task_id": "task-1",
        "lane_id": "lane-a",
        "policy_id": "pol-1",
        "prioritization_policy_id": "prio-1",
        "sequencing_policy_id": "seqp-1",
        "version": "1.0.0",
        "decision_log_id": "dl-1",
        "decision_id": "dec-1",
        "stage_run_id": "sr-1",
        "integrator_id": "integrator-default",
        "role_binding_id": "rb-sensor",
        "project_id": "proj-a",
        "item_id": "item-1",
        "backlog_entry_id": "bl-contract",
        "stage": "build",
        "flow_id": "flow-contract",
        "source": "byok",
        "provider": "anthropic",
        "name": "contract",
        "view_id": "board",
        "kind": "state-table",
        "eval_id": "eval-1",
        "eval_run_id": "er-1",
        "connection_id": "team-chat",
        "budget_id": "monthly",
        "request_id": VIEW_REQUEST,
        "token_id": "tok-contract",
    }
    if op_id in ("getDefinitionVersion", "getDefinitionVersionOutcomes"):
        ids = {**ids, "version": "1"}
    if op_id == "amendItem":  # a queued item admitted with a spec
        ids = {**ids, "item_id": "item-admitted"}
    if "{principal_id}" in path:
        # A member's own personal credential: a Claude API key.
        ids = {**ids, "principal_id": f"op-{role}", "provider": "claude", "kind": "key"}
    if op_id in ("changeMemberRole", "removeMember"):
        # A viewer member of its own, whom an admin moves to member and then removes.
        ids = {**ids, "principal_id": "op-member-target"}
    if op_id == "issueOperatorToken":  # an operator binding: the viewer's
        ids = {**ids, "role_binding_id": "rb-viewer"}
    if op_id == "removeCredential" and role == "operator":
        # An operator removes a subscription only (SY-DEC-033): aim it at one.
        ids = {**ids, "source": "byos", "provider": "claude"}
    for name, value in ids.items():
        path = path.replace("{" + name + "}", value)
    if op_id in (
        "getEffectiveDefinition",
        "listDefinitionVersions",
        "getDefinitionVersion",
        "getPickupPreview",
        "listRuns",
    ):
        path += "?project_id=proj-a"  # the project every project-confined token is scoped to
    if op_id == "getDefinitionVersionOutcomes":
        path += "?project_id=proj-a&eval_id=eval-1&eval_version=1.0.0"
    if op_id == "getItemThroughput":
        path += "?project_id=proj-a&days=3"
    if op_id == "getLaneRate":
        path += "?since=2026-01-01T00:00:00Z&until=2026-01-02T00:00:00Z"
    if op_id == "getUsage":
        path += "?from=2026-01-01T00:00:00Z&to=2026-01-02T00:00:00Z&project_id=proj-a"
    if op_id == "getProjectHandActions":
        path += "?since=2026-12-07T00:00:00Z"
    body: Any = BODIES.get(op_id)
    if op_id == "createTask":
        # A sensor files sensor tasks, a grooming agent grooming tasks (createTask's rule).
        body = {**body, "origin": {"grooming-agent": "grooming"}.get(role, "sensor")}
    return path, body


BODIES: dict[str, Any] = {
    "admitItem": {
        "id": "item-admitted",
        "project_id": "proj-a",
        "title": "An admitted item",
        "lane": "example",
        "repository": "example/app",
        "needs": ["secret:EXAMPLE_DEPLOY_TOKEN"],
        "blocked_by": ["item-1"],
        "spec": {
            "outcome": "the contract test admits an item",
            "runner": "platform",
            "acceptance": [{"test": "tests/test_api_contract.py", "name": "it is admitted"}],
        },
    },
    "createAdhocJob": {"project_id": "proj-a", "lane": "example", "prompt": "What is ten?"},
    "requestItemChange": {"answer": "resume", "reason": "the contract test asks"},
    "startDrain": {"reason": "the contract test drains"},
    "resumeDrain": {"reason": "the contract test resumes"},
    "amendItem": {"priority": 5, "reason": "the contract test amends"},
    "createBacklogEntry": {
        "id": "bl-contract",
        "project_id": "proj-a",
        "title": "A backlog entry",
        "lane": "example",
        "blocked_by": ["item-1"],
        "milestone": "contract-milestone",
        "spec": {
            "outcome": "the contract test writes a backlog entry",
            "runner": "local-agent",
            "acceptance": [{"test": "tests/test_api_contract.py", "name": "it is listed"}],
        },
    },
    "updateProviderConfig": {"provider": "claude", "model": "opus", "effort": "high"},
    # Notification addresses (sy-notify-addresses-api-v2): an email binding, preferences, and
    # the notifier's calls (their ids are the flow's, after the scenario's loop).
    "startAddressBinding": {"channel": "email", "address": "op@example.com"},
    "setNotifyPreferences": {"escalation": ["email"], "decision": []},
    "claimDeliveries": {"limit": 5},
    "recordDeliveryOutcome": {"lease_id": "lease-x", "outcome": "sent", "delivery_ref": "m-1"},
    "submitNotificationAnswer": {
        "notification_id": "0" * 32,
        "answer": "confirm",
        "address": {"channel": "slack", "value": "TCONTRACT/UCONTRACT"},
        "interaction": "i-1",
    },
    # The workspace's own board: a fork of the built-in one, its spec as shipped.
    "saveView": {"title": "Our board", "spec": views.builtin_views()["board"]["spec"]},
    "createViewRequest": {"prompt": "Our board, grouped by owner", "base_view_id": "board"},
    # A connection to the test channel adapter `fake` (installed for the scenario, below).
    "putConnection": {
        "direction": "out",
        "connector": "fake",
        "scope": "workspace",
        "settings": {"ROOM": "ops"},
        "secrets": ["bot"],
    },
    # A workspace budget of 100 USD a calendar month.
    "putBudget": {
        "scope": "workspace",
        "period": "month",
        "limit": {"amount": 100, "currency": "USD"},
    },
    "adoptDefinitionVersion": {
        "text": states.shipped_text().replace('limit = "10m"', 'limit = "30m"', 1),
        "project_id": "proj-a",
        "reason": "the contract test adopts a table",
    },
    "checkDefinition": {"text": states.shipped_text()},
    "startCodexSignIn": {"name": "contract"},
    "setCredential": {"files": {"ANTHROPIC_API_KEY": "contract-key"}},
    "setPersonalCredential": {"files": {"ANTHROPIC_API_KEY": "contract-personal-key"}},
    "changeMemberRole": {"role": "member"},
    "updateStageCredentialSetting": {"credential_pin": None, "credential_kind": "key"},
    "updateItemCredentialSetting": {"credential_pin": "byos/claude/team", "credential_kind": None},
    "startClaudeSignIn": {"name": "contract"},
    "submitClaudeSignIn": {"code": "good-code"},
    "updateBacklogEntry": {"title": "A renamed backlog entry", "lane": None, "milestone": None},
    "rankBacklogEntry": {"to": "top"},
    "dropBacklogEntry": {"reason": "the contract test drops it"},
    "admitBacklogEntry": {"repository": "example/app", "needs": []},
    "createTask": task("task-new", origin="sensor", state="backlog"),
    "updateTask": {"title": "Renamed"},
    "claimTask": {"lane_id": "lane-a", "execution_binding_id": "eb-1"},
    "advanceTask": {"state": "in_progress", "stage": "build"},
    "handBackTask": {"handback_reason": "no", "handback_evidence": ["e"]},
    "blockTask": {"blocked_reason": "waiting"},
    "unblockTask": {"reason": "unblocked"},
    "cancelTask": {"reason": "obsolete"},
    "requeueTask": {"reason": "retry"},
    "createLane": {
        "id": "lane-new",
        "workspace_id": WS,
        "name": "new",
        "scope": "dispatcher",
        "max_concurrent_chains": 1,
    },
    "updateLane": {"max_concurrent_chains": 2},
    "createEval": {
        "id": "eval-new",
        "workspace_id": WS,
        "version": "1.0.0",
        "name": "merged with no one in the loop",
        "subject": "chain",
        "method": "deterministic",
        "check": "merged-unattended",
        "criteria": ["the item merged with no person-owned stay"],
        "absent_state": {"behaviour": "record"},
        "posture": "advisory",
    },
    "proposeEvalVersion": {
        "id": "eval-1",
        "workspace_id": WS,
        "version": "2.0.0",
        "name": "merged with no one in the loop",
        "subject": "chain",
        "method": "deterministic",
        "check": "merged-unattended",
        "criteria": ["the item merged with no person-owned stay"],
        "absent_state": {"behaviour": "record"},
        "posture": "advisory",
    },
    "createEvalRun": {"subject_ref": "item-1"},
    "createPolicy": {
        "id": "pol-new",
        "workspace_id": WS,
        "version": "1.0.0",
        "scope": "global",
        "kind": "retention",
        "parameters": {},
        "enforcement": "record",
        "absent_state": {"behaviour": "record"},
    },
    "proposePolicyVersion": {
        "id": "pol-1",
        "workspace_id": WS,
        "version": "2.0.0",
        "scope": "global",
        "kind": "merge_gate",
        "parameters": {
            "regime": "conductor_product_pr",
            "review_count": 1,
            "red_never_merges": True,
            "force_merge": False,
        },
        "enforcement": "refuse",
        "absent_state": {"behaviour": "record"},
    },
    "createDecision": {
        "id": "dec-new",
        "workspace_id": WS,
        "project_id": "proj-a",
        "question": "Which?",
        "default": "a",
        "decide_by": "2026-12-01T00:00:00Z",
        "state": "open",
    },
    "answerDecision": {"resolution": "native"},
    "submitStageRunResult": {"state": "succeeded"},
    "createAlert": {
        "id": "alert-new",
        "workspace_id": WS,
        "kind": "sensor_finding",
        "summary": "found",
        "subject": {"kind": "project", "ref": "proj-a"},
        "state": "open",
        "detected_at": "2026-11-12T00:00:00Z",
    },
    "instructIntegrator": {"task_id": "task-1", "chain_id": "chain-x"},
    "issueServiceAccountToken": {"agent_role": "sensor", "project_id": "proj-a"},
    "issueOperatorToken": {"on_behalf_of": "contract-human"},
    "createRoleBinding": {
        "id": "rb-new",
        "workspace_id": WS,
        "principal": {"kind": "agent", "id": "sa-new"},
        "role": "agent-service-account",
        "scope": {"kind": "workspace"},
    },
}


@requires_postgres
def test_roles_outside_the_matrix_are_forbidden(api: Api) -> None:
    """Every operation refuses every role outside its x-sortyard-roles with the 403 the spec
    declares."""
    for op_id in sorted(permissions.OPERATIONS):
        method, _, op = SPEC_OPS[op_id]
        path, body = target(op_id)
        for role in ROLES:
            if role in op["x-sortyard-roles"]:
                continue
            r = api.call(method, path, role, body)
            assert r.status == 403, (op_id, role, r.status, r.body)
            check_response(op_id, r)


@requires_postgres
def test_unauthenticated_calls_are_refused(api: Api) -> None:
    for op_id in sorted(permissions.OPERATIONS):
        method, _, _ = SPEC_OPS[op_id]
        path, body = target(op_id)
        r = api.call(method, path, None, body)
        assert r.status == 401, (op_id, r.status)
        check_response(op_id, r)


# A successful call of every routed operation, in an order the state machines accept; each
# response is checked against the spec. Roles are the matrix's; ``expect`` is the success code.
SCENARIO: list[tuple[str, str, int]] = [
    ("getSession", "viewer", 200),
    ("listItemProjects", "grooming-agent", 200),
    ("getProviderConfig", "conductor", 200),
    ("updateProviderConfig", "admin", 200),
    ("listSubscriptions", "viewer", 200),
    ("startCodexSignIn", "admin", 201),
    ("pollCodexSignIn", "admin", 200),  # run after the loop, on the flow started in it
    ("cancelCodexSignIn", "admin", 200),  # likewise
    ("setCredential", "admin", 201),
    ("listCredentials", "viewer", 200),
    ("listViews", "viewer", 200),
    ("getView", "operator", 200),
    ("saveView", "operator", 201),
    ("createViewRequest", "operator", 201),
    ("listViewRequests", "viewer", 200),
    ("getViewRequest", "viewer", 200),
    ("putConnection", "admin", 201),
    ("listConnections", "viewer", 200),
    ("deleteConnection", "admin", 204),
    ("putBudget", "admin", 201),
    ("listBudgets", "viewer", 200),
    ("deleteBudget", "admin", 204),
    ("listEvents", "notifier", 200),
    ("streamEvents", "conductor", 200),
    ("listNotifyChannels", "viewer", 200),
    ("startAddressBinding", "operator", 201),
    ("listAddressBindings", "operator", 200),
    ("getNotifyPreferences", "viewer", 200),
    ("setNotifyPreferences", "operator", 200),
    # Run after the loop, in the order a binding goes through them (notify_flow).
    ("claimDeliveries", "notifier", 200),
    ("recordDeliveryOutcome", "notifier", 200),
    ("redeemBindingLink", "operator", 200),
    ("submitNotificationAnswer", "notifier", 200),
    ("acceptAddressBinding", "admin", 200),
    ("removeAddressBinding", "operator", 204),
    ("getDefaultDefinition", "viewer", 200),
    ("checkDefinition", "operator", 200),
    ("adoptDefinitionVersion", "operator", 201),
    ("listDefinitionVersions", "viewer", 200),
    ("getDefinitionVersion", "viewer", 200),
    ("getEffectiveDefinition", "viewer", 200),
    ("removeCredential", "admin", 204),
    ("setPersonalCredential", "operator", 201),
    ("listPersonalCredentials", "operator", 200),
    ("removePersonalCredential", "operator", 204),
    ("listMembers", "viewer", 200),
    ("changeMemberRole", "admin", 200),
    ("removeMember", "admin", 204),
    ("updateStageCredentialSetting", "admin", 200),
    ("updateItemCredentialSetting", "operator", 200),
    ("startClaudeSignIn", "admin", 201),
    ("pollClaudeSignIn", "admin", 200),  # run after the loop, on the flow started in it
    ("submitClaudeSignIn", "admin", 200),  # likewise, once the Job waits for the code
    ("cancelClaudeSignIn", "admin", 200),  # likewise
    ("getProjectQueue", "grooming-agent", 200),
    ("listProjectAsks", "grooming-agent", 200),
    ("getPickupPreview", "viewer", 200),
    ("listItems", "viewer", 200),
    ("getItemThroughput", "conductor", 200),
    ("getLaneRate", "viewer", 200),
    ("getUsage", "viewer", 200),
    ("getProjectHandActions", "viewer", 200),
    ("getItem", "conductor", 200),
    ("getItemTimeline", "viewer", 200),
    ("listItemRequests", "viewer", 200),
    ("listItemRuns", "grooming-agent", 200),
    ("listRuns", "filer", 200),
    ("getItemFindings", "viewer", 200),
    ("getItemLog", "filer", 200),
    ("requestItemChange", "operator", 202),
    ("getDrain", "viewer", 200),
    ("startDrain", "operator", 201),
    ("resumeDrain", "admin", 200),
    ("admitItem", "grooming-agent", 201),
    ("createAdhocJob", "operator", 201),  # run after the loop, under the non-code stage
    ("amendItem", "operator", 200),
    ("createBacklogEntry", "grooming-agent", 201),
    ("listBacklog", "viewer", 200),
    ("getBacklogEntry", "conductor", 200),
    ("updateBacklogEntry", "operator", 200),
    ("rankBacklogEntry", "admin", 200),
    ("dropBacklogEntry", "operator", 200),
    ("admitBacklogEntry", "operator", 201),  # run after the loop, on an entry of its own
    ("listTasks", "viewer", 200),
    ("getTask", "conductor", 200),
    ("createTask", "sensor", 201),
    ("updateTask", "grooming-agent", 200),
    ("markTaskReady", "grooming-agent", 200),
    ("listLanes", "conductor", 200),
    ("getLane", "viewer", 200),
    ("createLane", "operator", 201),
    ("updateLane", "operator", 200),
    ("listPolicies", "conductor", 200),
    ("getPolicy", "viewer", 200),
    ("listPolicyVersions", "viewer", 200),
    ("getPolicyVersion", "conductor", 200),
    ("createPolicy", "operator", 201),
    ("proposePolicyVersion", "admin", 201),
    ("listPrioritizationPolicies", "grooming-agent", 200),
    ("getPrioritizationPolicy", "conductor", 200),
    ("listPrioritizationPolicyVersions", "viewer", 200),
    ("getPrioritizationPolicyVersion", "viewer", 200),
    ("listSequencingPolicies", "grooming-agent", 200),
    ("getSequencingPolicy", "conductor", 200),
    ("listSequencingPolicyVersions", "viewer", 200),
    ("getSequencingPolicyVersion", "viewer", 200),
    ("listEvals", "conductor", 200),
    ("getEval", "viewer", 200),
    ("listEvalVersions", "viewer", 200),
    ("getEvalVersion", "conductor", 200),
    ("createEval", "operator", 201),
    ("proposeEvalVersion", "admin", 201),
    ("createEvalRun", "conductor", 202),
    ("listEvalRuns", "viewer", 200),
    ("getEvalRun", "conductor", 200),
    ("getDefinitionVersionOutcomes", "conductor", 200),
    ("listDecisionLog", "grooming-agent", 200),
    ("getDecisionLogEntry", "viewer", 200),
    ("listDecisions", "viewer", 200),
    ("getDecision", "conductor", 200),
    ("createDecision", "conductor", 201),
    ("answerDecision", "operator", 200),
    ("getStageRunContextPacket", "build-worker", 200),
    ("submitStageRunResult", "build-worker", 200),
    ("createAlert", "sensor", 201),
    ("createRoleBinding", "admin", 201),
    ("issueServiceAccountToken", "admin", 201),
    ("listRoleBindings", "viewer", 200),
    ("listRoleBindingTokens", "admin", 200),
    ("revokeToken", "admin", 200),
    ("issueOperatorToken", "admin", 201),
    ("claimTask", "conductor", 201),
    ("listTaskDecisionLog", "viewer", 200),
    ("advanceTask", "conductor", 200),
    ("blockTask", "grooming-agent", 200),
    ("unblockTask", "conductor", 200),
    ("handBackTask", "conductor", 200),
    ("requeueTask", "operator", 200),
    ("cancelTask", "admin", 200),
    ("deleteLane", "operator", 204),
    ("instructIntegrator", "conductor", 202),  # run last, on a task of its own (below)
    ("renewSession", "filer", 201),
]
# Scenario calls aimed elsewhere than target(): only a backlog task is made ready, and the
# lane created above is the one deleted.
RETARGET = {
    "markTaskReady": ("/tasks/task-1/", "/tasks/task-backlog/"),
    "deleteLane": ("/lanes/lane-a", "/lanes/lane-new"),
}


def install_fake_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test notification channel adapter `fake` under SY-DEC-042's entry point group, as
    tests/test_auth_adapter.py registers auth providers."""
    real = metadata.entry_points

    def entry_points(**kwargs: Any) -> Any:
        if kwargs.get("group") == connections.OUT_GROUP:
            return [
                metadata.EntryPoint(
                    "fake", "tests.test_api_connections:FakeChannel", connections.OUT_GROUP
                )
            ]
        return real(**kwargs)

    monkeypatch.setattr(metadata, "entry_points", entry_points)


def test_the_scenario_covers_every_routed_operation() -> None:
    assert {op for op, _, _ in SCENARIO} == set(permissions.OPERATIONS)


def test_list_runs_is_in_the_spec_and_the_permission_table() -> None:
    """CASE 6 (sy-api-runs): listRuns is a spec read with its parameters and response, routed
    in the permission table with the roles of listItemRuns."""
    assert "listRuns" in SPEC_OPS
    method, path, op = SPEC_OPS["listRuns"]
    assert (method, path) == ("GET", "/v1/workspaces/{workspace_id}/runs")
    named = {p.get("name") or p["$ref"].rsplit("/", 1)[-1] for p in op["parameters"]}
    assert named == {"project_id", "state", "open", "since", "cursor", "limit"}
    shape = op["responses"]["200"]["content"]["application/json"]["schema"]
    stay = shape["properties"]["items"]["items"]["properties"]
    assert set(stay) == {
        "item_id", "title", "sequence", "state", "state_kind", "owner", "dispatch", "attempt",
        "entered_at", "left_at", "deadline",
    }  # fmt: skip
    assert "next_cursor" in shape["properties"]
    routed = permissions.OPERATIONS["listRuns"]
    assert (routed.method, routed.path) == (method, path)
    assert routed.roles == permissions.OPERATIONS["listItemRuns"].roles
    assert set(op["x-sortyard-roles"]) == set(SPEC_OPS["listItemRuns"][2]["x-sortyard-roles"])


def test_a_backlog_entry_milestone_is_in_the_spec() -> None:
    """CASE 6 (sy-backlog-milestones): a backlog entry carries `milestone`, a slug or null, set
    by createBacklogEntry and updateBacklogEntry, and listBacklog filters by it."""
    slug = "^[a-z0-9-]{1,64}$"
    entry = OPENAPI["components"]["schemas"]["BacklogEntry"]
    assert "milestone" in entry["required"]
    assert entry["properties"]["milestone"]["type"] == ["string", "null"]
    assert entry["properties"]["milestone"]["pattern"] == slug
    for name in ("createBacklogEntry", "updateBacklogEntry"):
        body = SPEC_OPS[name][2]["requestBody"]["content"]["application/json"]["schema"]
        assert body["properties"]["milestone"]["pattern"] == slug, name
        assert body["properties"]["milestone"]["type"] == ["string", "null"], name
    method, _, op = SPEC_OPS["listBacklog"]
    assert method == "GET"
    named = {p.get("name") or p["$ref"].rsplit("/", 1)[-1]: p for p in op["parameters"]}
    assert set(named) == {"state", "milestone", "cursor", "limit"}
    assert named["milestone"]["in"] == "query"
    assert named["milestone"]["schema"]["pattern"] == slug


def persisted(api: Api) -> dict[str, str]:
    """What the store holds, table by table (a digest of each), to tell a replay's effects."""
    with api.db() as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'sortyard'"
                " AND table_type = 'BASE TABLE' ORDER BY 1"
            ).fetchall()
        ]
        return {
            table: conn.execute(
                f"SELECT md5(coalesce(string_agg(t::text, ',' ORDER BY t::text), ''))"
                f" FROM sortyard.{table} AS t"
            ).fetchone()[0]  # type: ignore[index]
            for table in tables
        }


def settled(doc: Any) -> Any:
    """An object without the time it was last written, at any depth."""
    if isinstance(doc, dict):
        return {k: settled(v) for k, v in doc.items() if k != "updated_at"}
    if isinstance(doc, list):
        return [settled(v) for v in doc]
    return doc


def stored_rows(api: Api) -> dict[str, list[str]]:
    """Every row the store holds, table by table, as JSON (``updated_at`` included)."""
    with api.db() as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'sortyard'"
                " AND table_type = 'BASE TABLE' ORDER BY 1"
            ).fetchall()
        ]
        return {
            table: sorted(
                json.dumps(row[0], sort_keys=True, default=str)
                for row in conn.execute(f"SELECT to_jsonb(t) FROM sortyard.{table} AS t")
            )
            for table in tables
        }


# Where a request is recorded as one of its own (spec/NOTES.md, `converges`).
EVENT_TABLES = {"event", "audit_log"}

# Per table, the rows a request took away and the rows it left (a rewritten row is both).
Effect = dict[str, tuple[list[str], list[str]]]


def effect(before: dict[str, list[str]], after: dict[str, list[str]]) -> Effect:
    """What a request changed in the store, between two stored_rows() snapshots."""
    out: Effect = {}
    for table in sorted(set(before) | set(after)):
        gone = list(before.get(table, []))
        new = []
        for row in after.get(table, []):
            if row in gone:
                gone.remove(row)
            else:
                new.append(row)
        if gone or new:
            out[table] = (gone, new)
    return out


def settle_row(row: str) -> str:
    return json.dumps(settled(json.loads(row)), sort_keys=True)


def added(eff: Effect) -> dict[str, int]:
    """Rows a request added, net, table by table."""
    return {t: len(new) - len(gone) for t, (gone, new) in eff.items() if len(new) != len(gone)}


def converged(first: Effect, replay: Effect) -> list[str]:
    """How a converging replay did other than record itself again, or []: the only rows it
    rewrote are ones the first request wrote, and only their ``updated_at``; the only rows it
    added are event rows, as many in each event table as the first request added there."""
    problems = []
    for table in sorted(set(first) | set(replay)):
        gone, new = replay.get(table, ([], []))
        fresh = [settle_row(r) for r in new]
        written = [settle_row(r) for r in first.get(table, ([], []))[1]]
        for row in gone:
            was = settle_row(row)
            if was not in fresh:
                problems.append(f"{table}: changed or removed {row}")
                continue
            fresh.remove(was)
            if was not in written:
                problems.append(f"{table}: moved updated_at on a row the first left alone {row}")
        if fresh and table not in EVENT_TABLES:
            problems.append(f"{table}: added {fresh}")
        if table in EVENT_TABLES and len(fresh) != added(first).get(table, 0):
            problems.append(f"{table}: added {len(fresh)}, the first {added(first).get(table, 0)}")
    return problems


def repeated(first: Effect, replay: Effect) -> list[str]:
    """How a repeating replay did other than the first request's effect again, or []: it adds
    rows of its own, as many to each table as the first did."""
    problems = []
    if not added(replay):
        problems.append(f"added no row: {sorted(replay)}")
    if added(replay) != added(first):
        problems.append(f"added {added(replay)}, the first {added(first)}")
    return problems


def test_the_store_checks_refuse_a_replay_beyond_its_declaration() -> None:
    """converged() and repeated() on hand-made snapshots: a converging replay that changes a
    field, moves updated_at on a row the first left alone, adds a row outside the event
    tables or records itself twice is refused; a repeating replay that adds nothing is."""

    def row(**doc: Any) -> str:
        return json.dumps(doc, sort_keys=True)

    entry = row(id="bl-1", rank=1, updated_at="t1")
    other = row(id="bl-2", rank=2, updated_at="t0")
    ev = [row(id=f"ev-{n}", kind="rank") for n in range(3)]
    start = {"backlog_entry": [row(id="bl-1", rank=0, updated_at="t0"), other], "event": []}
    ranked = {"backlog_entry": [entry, other], "event": ev[:1]}
    first = effect(start, ranked)

    def replay(entries: list[str], events: list[str], **more: list[str]) -> list[str]:
        return converged(first, effect(ranked, {"backlog_entry": entries, "event": events, **more}))

    assert replay([row(id="bl-1", rank=1, updated_at="t2"), other], ev[:2]) == []
    assert replay([row(id="bl-1", rank=5, updated_at="t2"), other], ev[:2])
    assert replay([entry, row(id="bl-2", rank=2, updated_at="t2")], ev[:2])
    assert replay([entry, other], ev[:3])
    assert replay([entry, other], ev[:1])
    assert replay([entry, other], ev[:2], lane=[row(id="lane-x")])
    tokens = {"token": [row(id="tok-1")], "audit_log": [row(id="a-1")]}
    issued = effect({"token": [], "audit_log": []}, tokens)
    assert (
        repeated(
            issued,
            effect(
                tokens,
                {
                    **tokens,
                    "token": [row(id="tok-1"), row(id="tok-2")],
                    "audit_log": [row(id="a-1"), row(id="a-2")],
                },
            ),
        )
        == []
    )
    assert repeated(issued, effect(tokens, tokens))
    assert repeated(issued, effect(tokens, {**tokens, "audit_log": [row(id="a-1"), row(id="a-2")]}))


# A replay under the same key with another body, for the operations that compare the body:
# (the other body, the status, the reason code).
DIFFERENT: dict[str, tuple[Any, int, str | None]] = {
    "admitItem": ({**BODIES["admitItem"], "title": "Another title"}, 409, "different_item"),
    "createBacklogEntry": (
        {**BODIES["createBacklogEntry"], "title": "Another title"},
        409,
        "different",
    ),
    "admitBacklogEntry": ({"repository": "example/other", "needs": ["x"]}, 200, None),
}


def check_replay(
    api: Api,
    op_id: str,
    role: str,
    path: str,
    body: Any,
    first: Response,
    before_first: dict[str, list[str]],
) -> None:
    """A POST, replayed, does what its x-sortyard-idempotency states (spec/NOTES.md), in its
    answer and in what the store holds afterwards, set against what the first request did
    (``before_first``: stored_rows() before it)."""
    method, _, op = SPEC_OPS[op_id]
    if method != "POST":
        return
    declared = op["x-sortyard-idempotency"]
    case = declared.get("by_state", {}).get(body.get("state") if isinstance(body, dict) else None)
    replay, status = (case or declared)["replay"], (case or declared)["status"]
    rows_before = stored_rows(api)
    first_effect = effect(before_first, rows_before)
    signalled = list(api.signals.sent) if api.signals else []
    again = api.call(method, path, role, body)
    replay_effect = effect(rows_before, stored_rows(api))
    signals = api.signals.sent[len(signalled) :] if api.signals else []
    check_response(op_id, again)
    assert str(again.status) == status, (op_id, declared, again.status, again.body)
    changed = sorted(replay_effect)
    if replay != "repeats":
        assert signals == [], (op_id, "a replay signalled a workflow", signals)
    if replay == "refused":
        # Refused with its reason, and nothing changed.
        assert again.body.get("reason_code"), (op_id, again.body)
        assert changed == [], (op_id, "a refused replay changed", changed)
    elif replay == "returns-existing":
        # The stored object, and nothing changed.
        assert again.body == first.body, (op_id, first.body, again.body)
        assert changed == [], (op_id, "a returning replay changed", changed)
    elif replay == "converges":
        # Recorded again (an event, updated_at), the object otherwise as the first left it,
        # in the answer and in the store.
        assert settled(again.body) == settled(first.body), (op_id, first.body, again.body)
        problems = converged(first_effect, replay_effect)
        assert problems == [], (op_id, "a converging replay", problems)
    else:  # repeats: a new effect each time, kept
        assert again.status == first.status and again.body != first.body, (op_id, again.body)
        problems = repeated(first_effect, replay_effect)
        assert problems == [], (op_id, "a repeating replay", problems)
        if op_id == "requestItemChange":
            # Its effect is outside the store: the item's workflow is signalled again, with
            # a request of its own.
            assert len(signals) == 1 and signals[0] != signalled[-1], (op_id, signals)
    if op_id in DIFFERENT:
        other, other_status, reason = DIFFERENT[op_id]
        held = persisted(api)
        r = api.call(method, path, role, other)
        check_response(op_id, r)
        assert r.status == other_status, (op_id, r.status, r.body)
        if reason is None:
            assert r.body == first.body, (op_id, first.body, r.body)
        else:
            assert r.body.get("reason_code") == reason, (op_id, r.body)
        assert persisted(api) == held, (op_id, "a replay with another body changed the store")


def check_create_replay_after_edits(api: Api) -> None:
    """createBacklogEntry, replayed once the entry was updated and ranked, answers the entry
    as it now stands (not its first answer) and changes nothing; another body is refused."""
    entry = BODIES["createBacklogEntry"]
    current = api.ws("GET", f"/backlog/{entry['id']}", "grooming-agent")
    assert current.status == 200, current.body
    assert current.body["title"] == BODIES["updateBacklogEntry"]["title"], current.body
    for body, status in ((entry, 200), ({**entry, "title": "Another title"}, 409)):
        before = persisted(api)
        again = api.ws("POST", "/backlog", "grooming-agent", body)
        check_response("createBacklogEntry", again)
        assert again.status == status, (again.status, again.body)
        if status == 200:
            assert again.body == current.body, (current.body, again.body)
        else:
            assert again.body.get("reason_code") == "different", again.body
        assert persisted(api) == before, "a createBacklogEntry replay changed the store"


def listed_revision(api: Api, role: str, path: str) -> str:
    """A removal's ``path`` with the revision its listing gives the credential (R3)."""
    if "/principals/" in path:
        listing, _, rest = path.rpartition("/credentials/")
        got = api.call("GET", f"{listing}/credentials", role)
        provider, kind, name = rest.split("/")
        found = [
            c["revision"]
            for c in got.body.get("items", [])
            if (c["provider"], c["kind"], c["name"]) == (provider, kind, name)
        ]
    else:
        base, _, rest = path.partition("/credentials/")
        got = api.call("GET", f"{base}/credentials", "admin")
        kind, _, name = rest.rpartition("/")
        found = [
            c["revision"]
            for k in got.body.get("kinds", [])
            for c in k["credentials"]
            if (k["kind"], c["name"]) == (kind, name)
        ]
    return f"{path}?revision={found[0]}" if found and found[0] else path


SLACK_ADDRESS = "TCONTRACT/UCONTRACT"
NOTIFY_FLOW = (
    "claimDeliveries",
    "recordDeliveryOutcome",
    "redeemBindingLink",
    "submitNotificationAnswer",
    "acceptAddressBinding",
    "removeAddressBinding",
)


def notify_call(
    api: Api, op_id: str, role: str, path: str, body: Any = None, expect: int = 200
) -> Response:
    method, _, _ = SPEC_OPS[op_id]
    rows = stored_rows(api) if method == "POST" else {}
    with as_person(api, op_id):
        r = api.call(method, f"/v1/workspaces/{WS}/notify" + path, role, body)
        assert r.status == expect, (op_id, r.status, r.body)
        check_response(op_id, r)
        if op_id != "claimDeliveries":
            # A claim replayed claims what is eligible then: here nothing, so it adds no row
            # (its repeat is held by tests/test_notify_addresses.py, CASE 2).
            check_replay(api, op_id, role, f"/v1/workspaces/{WS}/notify" + path, body, r, rows)
    return r


def notify_flow(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator's email binding the loop started: claimed, sent, redeemed and removed; an
    admin's Slack binding confirmed by the notifier and accepted (step-up passed by hand)."""
    from sortyard.api import notify

    monkeypatch.setattr(notify, "step_up_ok", lambda *a, **k: None)
    with as_person(api, "startAddressBinding"):
        slack = api.ws(
            "POST", "/notify/bindings", "admin", {"channel": "slack", "address": SLACK_ADDRESS}
        )
    assert slack.status == 201, slack.body
    claimed = notify_call(api, "claimDeliveries", "notifier", "/deliveries/claim", {"limit": 5})
    rows = {d["address"]["channel"]: d for d in claimed.body["items"]}
    assert set(rows) == {"email", "slack"}, claimed.body
    email = rows["email"]
    notify_call(
        api,
        "recordDeliveryOutcome",
        "notifier",
        f"/deliveries/{email['id']}/outcome",
        {"lease_id": email["lease_id"], "outcome": "sent", "delivery_ref": "m-1"},
    )
    notify_call(
        api, "redeemBindingLink", "operator", f"/links/{email['notification']['id']}/redeem"
    )
    answer = {
        **BODIES["submitNotificationAnswer"],
        "notification_id": rows["slack"]["notification"]["id"],
    }
    notify_call(api, "submitNotificationAnswer", "notifier", "/answers", answer)
    notify_call(api, "acceptAddressBinding", "admin", f"/bindings/{slack.body['id']}/accept")
    notify_call(
        api,
        "removeAddressBinding",
        "operator",
        f"/bindings/{email['notification']['binding_id']}",
        expect=204,
    )


@requires_postgres
def test_every_operation_succeeds_as_the_spec_says(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SORTYARD_DRAIN_ENABLED", "true")  # chart drain.enabled: startDrain runs
    install_fake_channel(monkeypatch)  # putConnection names an installed adapter
    monkeypatch.setenv("SORTYARD_NOTIFY_CHANNELS", "email,slack")  # the chart's notify.channels
    flow = claude = ""
    for op_id, role, expect in SCENARIO:
        method, _, op = SPEC_OPS[op_id]
        assert role in op["x-sortyard-roles"], (op_id, role)
        path, body = target(op_id, role)
        if op_id in ("instructIntegrator", "admitBacklogEntry", "pollCodexSignIn"):
            continue
        if op_id in ("cancelCodexSignIn", "pollClaudeSignIn", "submitClaudeSignIn"):
            continue
        if op_id in ("cancelClaudeSignIn", "createAdhocJob"):
            continue
        if op_id in NOTIFY_FLOW:
            continue
        if op_id in RETARGET:
            path = path.replace(*RETARGET[op_id])
        if op_id in ("removeCredential", "removePersonalCredential"):
            path = listed_revision(api, role, path)
        rows = stored_rows(api) if method == "POST" else {}
        with as_person(api, op_id):
            r = api.call(method, path, role, body)
            assert r.status == expect, (op_id, r.status, r.body)
            check_response(op_id, r)
            check_replay(api, op_id, role, path, body, r, rows)
        if op_id == "rankBacklogEntry":
            check_create_replay_after_edits(api)
        if op_id == "startCodexSignIn":
            flow = r.body["flow_id"]
        if op_id == "startClaudeSignIn":
            claude = r.body["flow_id"]
    notify_flow(api, monkeypatch)
    # The sign-in the loop started: polled while pending, then cancelled.
    for op_id in ("pollCodexSignIn", "cancelCodexSignIn"):
        method, _, _ = SPEC_OPS[op_id]
        path = target(op_id)[0].replace("flow-contract", flow)
        r = api.call(method, path, "admin")
        assert r.status == 200, (op_id, r.status, r.body)
        check_response(op_id, r)
    # The Claude sign-in the loop started: polled, its code handed over once the Job (here
    # the channel written by hand) waits for one, then cancelled.
    assert api.cluster is not None
    notes = api.cluster.objects[("secret", CHANNEL)]["metadata"]["annotations"]
    for op_id in ("pollClaudeSignIn", "submitClaudeSignIn", "cancelClaudeSignIn"):
        if op_id == "submitClaudeSignIn":
            notes[PREFIX + "state"] = "awaiting_code"
            notes[PREFIX + "authorize-url"] = "https://claude.ai/oauth/authorize?x=1"
        method, _, _ = SPEC_OPS[op_id]
        path = target(op_id)[0].replace("flow-contract", claude)
        rows = stored_rows(api)
        r = api.call(method, path, "admin", BODIES.get(op_id))
        assert r.status == 200, (op_id, r.status, r.body)
        check_response(op_id, r)
        check_replay(api, op_id, "admin", path, BODIES.get(op_id), r, rows)
    # An ad-hoc job is admitted once its project follows the non-code stage.
    follow = {"follow": "noncode-stage", "project_id": "proj-a", "reason": "ad-hoc jobs"}
    followed = api.ws("POST", "/definitions/state-table/versions", "operator", follow)
    assert followed.status == 201, followed.body
    path, body = target("createAdhocJob", "operator")
    rows = stored_rows(api)
    job = api.call("POST", path, "operator", body)
    assert job.status == 201, job.body
    check_response("createAdhocJob", job)
    check_replay(api, "createAdhocJob", "operator", path, body, job, rows)
    # The entry the loop admits is dropped by then: admit one of its own.
    fresh = {**BODIES["createBacklogEntry"], "id": "bl-in"}
    created = api.ws("POST", "/backlog", "operator", fresh)
    assert created.status == 201, created.body
    rows = stored_rows(api)
    admitted = api.ws("POST", "/backlog/bl-in/admit", "operator", BODIES["admitBacklogEntry"])
    assert admitted.status == 201, admitted.body
    check_response("admitBacklogEntry", admitted)
    check_replay(
        api,
        "admitBacklogEntry",
        "operator",
        f"/v1/workspaces/{WS}/backlog/bl-in/admit",
        BODIES["admitBacklogEntry"],
        admitted,
        rows,
    )
    # The landing needs a task that reached merging, on its own chain.
    api.insert("task", task("task-m", state="todo", lane_id="lane-m"))
    api.insert(
        "lane",
        {
            "id": "lane-m",
            "workspace_id": WS,
            "name": "m",
            "scope": "conductor",
            "max_concurrent_chains": 1,
        },
    )
    eb = api.doc("execution_binding", "eb-1") or {}
    api.insert("execution_binding", {**eb, "id": "eb-m", "task_id": "task-m"})
    tasks = f"/v1/workspaces/{WS}/tasks"
    chain = api.ws(
        "POST",
        "/tasks/task-m/claim",
        "conductor",
        {"lane_id": "lane-m", "execution_binding_id": "eb-m"},
    )
    assert chain.status == 201, chain.body
    for body in (
        {"state": "in_progress", "stage": "build"},
        {"state": "in_review"},
        {"state": "merging"},
    ):
        rows = stored_rows(api)
        advanced = api.ws("POST", "/tasks/task-m/advance", "conductor", body)
        assert advanced.status == 200, advanced.body
        check_replay(
            api, "advanceTask", "conductor", f"{tasks}/task-m/advance", body, advanced, rows
        )
    rows = stored_rows(api)
    landing = api.ws(
        "POST",
        "/integrators/integrator-default/landings",
        "conductor",
        {"task_id": "task-m", "chain_id": chain.body["id"]},
    )
    assert landing.status == 202, landing.body
    check_response("instructIntegrator", landing)
    check_replay(
        api,
        "instructIntegrator",
        "conductor",
        f"/v1/workspaces/{WS}/integrators/integrator-default/landings",
        {"task_id": "task-m", "chain_id": chain.body["id"]},
        landing,
        rows,
    )
    # The task lands: its advance into done, replayed, finds it done.
    rows = stored_rows(api)
    done = api.ws("POST", "/tasks/task-m/advance", "conductor", {"state": "done"})
    assert done.status == 200, done.body
    check_replay(
        api, "advanceTask", "conductor", f"{tasks}/task-m/advance", {"state": "done"}, done, rows
    )


@requires_postgres
def test_in_role_calls_are_never_refused_by_the_matrix(api: Api) -> None:
    """Every role inside an operation's x-sortyard-roles gets past authorization (its token is
    scoped to the target); whatever the outcome, it is a status the spec declares."""
    for op_id in sorted(permissions.OPERATIONS):
        method, _, op = SPEC_OPS[op_id]
        for role in op["x-sortyard-roles"]:
            path, body = target(op_id, role)
            with as_person(api, op_id):
                r = api.call(method, path, role, body)
            assert r.status not in (401, 403), (op_id, role, r.status, r.body)
            check_response(op_id, r)


@requires_postgres
def test_malformed_and_invalid_bodies(api: Api) -> None:
    r = api.call(
        "POST", f"/v1/workspaces/{WS}/tasks", "operator", None, content_type="application/json"
    )
    assert r.status == 400
    check_response("createTask", r)
    bad = task("task-bad", state="backlog")
    bad["surprise"] = True
    r = api.ws("POST", "/tasks", "operator", bad)
    assert r.status == 422
    check_response("createTask", r)
    r = api.ws("POST", "/tasks", "operator", task("task-bad2", state="merging"))
    assert r.status == 409
    check_response("createTask", r)
    r = api.ws("GET", "/tasks/nope", "operator")
    assert r.status == 404
    check_response("getTask", r)


@requires_postgres
def test_lists_paginate(api: Api) -> None:
    seen: list[str] = []
    cursor = ""
    while True:
        r = api.ws("GET", f"/tasks?limit=2{cursor}", "viewer")
        assert r.status == 200
        check_response("listTasks", r)
        seen += [t["id"] for t in r.body["items"]]
        if r.body.get("next_cursor") is None:
            break
        cursor = f"&cursor={r.body['next_cursor']}"
    assert len(seen) == len(set(seen)) >= 4
    filtered = api.ws("GET", "/tasks?project_id=proj-b", "viewer").body["items"]
    assert {t["project_id"] for t in filtered} == {"proj-b"}
    assert api.ws("GET", "/tasks?limit=0", "viewer").status == 400


def test_list_item_requests_is_in_the_spec_and_the_permission_table() -> None:
    """CASE 7 (sy-asks-inbox): listItemRequests reads the path requestItemChange posts to, for
    admin, operator and viewer, in the spec and in the permission table alike."""
    (method, path, op) = SPEC_OPS["listItemRequests"]
    assert method == "GET" and path.endswith("/items/{item_id}/requests")
    assert set(op["x-sortyard-roles"]) == {"admin", "operator", "viewer"}
    table = permissions.OPERATIONS["listItemRequests"]
    assert table.method == "GET"
    assert set(table.roles) == {"admin", "operator", "viewer"}


def test_the_connection_operations_are_in_the_spec_and_the_permission_table() -> None:
    """CASE 7 (sy-connector-registry): listConnections for admin, operator and viewer;
    putConnection and deleteConnection for admins; in the spec and the permission table alike."""
    want = {
        "listConnections": ("GET", "/connections", {"admin", "operator", "viewer"}),
        "putConnection": ("PUT", "/connections/{connection_id}", {"admin"}),
        "deleteConnection": ("DELETE", "/connections/{connection_id}", {"admin"}),
    }
    for op_id, (method, suffix, roles) in want.items():
        spec_method, path, op = SPEC_OPS[op_id]
        assert spec_method == method and path == "/v1/workspaces/{workspace_id}" + suffix
        assert set(op["x-sortyard-roles"]) == roles
        assert "x-sortyard-status" not in op
        table = permissions.OPERATIONS[op_id]
        assert (table.method, table.path, set(table.roles)) == (method, path, roles)


def test_the_budget_operations_are_in_the_spec_and_the_permission_table() -> None:
    """CASE 7 (sy-budget-api-v2): listBudgets for admin, operator and viewer; putBudget and
    deleteBudget for admins; in the spec and the permission table alike."""
    want = {
        "listBudgets": ("GET", "/budgets", {"admin", "operator", "viewer"}),
        "putBudget": ("PUT", "/budgets/{budget_id}", {"admin"}),
        "deleteBudget": ("DELETE", "/budgets/{budget_id}", {"admin"}),
    }
    for op_id, (method, suffix, roles) in want.items():
        spec_method, path, op = SPEC_OPS[op_id]
        assert spec_method == method and path == "/v1/workspaces/{workspace_id}" + suffix
        assert set(op["x-sortyard-roles"]) == roles
        assert "x-sortyard-status" not in op
        table = permissions.OPERATIONS[op_id]
        assert (table.method, table.path, set(table.roles)) == (method, path, roles)


def test_the_provider_config_entry_requires_its_kinds() -> None:
    """CASE 3 (sy-provider-kinds): getProviderConfig's entry requires `kinds`, a list of
    {provider_kind, store_kind} strings; the packaged console bundle carries the same schema,
    and updateProviderConfig's answer is unchanged (no kinds)."""
    _, _, op = SPEC_OPS["getProviderConfig"]
    body = op["responses"]["200"]["content"]["application/json"]["schema"]
    entry = body["properties"]["items"]["items"]
    assert "kinds" in entry["required"]
    kinds = entry["properties"]["kinds"]
    assert kinds["type"] == "array"
    pair = kinds["items"]
    assert pair["additionalProperties"] is False
    assert set(pair["required"]) == {"provider_kind", "store_kind"}
    assert pair["properties"]["provider_kind"]["type"] == "string"
    assert pair["properties"]["store_kind"]["type"] == "string"
    validator = jsonschema.Draft202012Validator(entry)
    good: dict[str, Any] = {
        "stage": "view",
        "provider": "claude",
        "model": "opus",
        "effort": None,
        "source": "default",
        "applied": False,
        "reason": "no view Jobs yet",
        "updated_by": None,
        "updated_at": None,
        "kinds": [],
    }
    assert validator.is_valid(good)
    assert not validator.is_valid({k: v for k, v in good.items() if k != "kinds"})
    assert not validator.is_valid({**good, "kinds": [{"provider_kind": "subscription"}]})
    assert "provider_kind" in views.BUNDLE.read_text()
    _, _, update = SPEC_OPS["updateProviderConfig"]
    assert "kinds" not in json.dumps(update["responses"]["200"])


NOTIFY_OPERATIONS = {
    "listNotifyChannels": ("GET", "/notify/channels", {"admin", "operator", "viewer"}),
    "listAddressBindings": ("GET", "/notify/bindings", {"admin", "operator", "viewer"}),
    "startAddressBinding": ("POST", "/notify/bindings", {"admin", "operator", "viewer"}),
    "acceptAddressBinding": (
        "POST",
        "/notify/bindings/{binding_id}/accept",
        {"admin", "operator", "viewer"},
    ),
    "removeAddressBinding": (
        "DELETE",
        "/notify/bindings/{binding_id}",
        {"admin", "operator", "viewer"},
    ),
    "redeemBindingLink": (
        "POST",
        "/notify/links/{notification_id}/redeem",
        {"admin", "operator", "viewer"},
    ),
    "getNotifyPreferences": (
        "GET",
        "/notify/preferences/{principal_id}",
        {"admin", "operator", "viewer"},
    ),
    "setNotifyPreferences": (
        "PUT",
        "/notify/preferences/{principal_id}",
        {"admin", "operator", "viewer"},
    ),
    "claimDeliveries": ("POST", "/notify/deliveries/claim", {"notifier"}),
    "recordDeliveryOutcome": ("POST", "/notify/deliveries/{delivery_id}/outcome", {"notifier"}),
    "submitNotificationAnswer": ("POST", "/notify/answers", {"notifier"}),
}


def test_the_notify_operations_are_in_the_spec_and_the_permission_table() -> None:
    """CASE 15 (sy-notify-addresses-api-v2): every operation of the item is in spec/openapi.json
    with its x-sortyard-roles and in permissions.OPERATIONS; notifier is a machine role. (Each
    write's AuditLog entry is held by tests/test_notify_addresses.py.)"""
    assert "notifier" in permissions.AGENT_ROLES
    for op_id, (method, suffix, roles) in NOTIFY_OPERATIONS.items():
        spec_method, path, op = SPEC_OPS[op_id]
        assert spec_method == method and path == "/v1/workspaces/{workspace_id}" + suffix
        assert set(op["x-sortyard-roles"]) == roles
        assert "x-sortyard-status" not in op
        table = permissions.OPERATIONS[op_id]
        assert (table.method, table.path, set(table.roles)) == (method, path, roles)


EVENT_OPERATIONS = {
    "listEvents": ("GET", "/events", "application/json"),
    "streamEvents": ("GET", "/events/stream", "text/event-stream"),
}


def test_the_event_routes_are_served_as_the_spec_declares_them() -> None:
    """CASE 6 (sy-notify-answer-api-v2): listEvents and streamEvents are no longer marked
    design, their roles are permissions.py's (the spec's four plus notifier), and their 200 is
    the declared content type; the live checks above hold every response to the spec's
    statuses and schemas (test_every_operation_succeeds_as_the_spec_says,
    test_roles_outside_the_matrix_are_forbidden,
    test_in_role_calls_are_never_refused_by_the_matrix)."""
    roles = {"admin", "operator", "viewer", "conductor", "notifier"}
    for op_id, (method, suffix, media) in EVENT_OPERATIONS.items():
        spec_method, path, op = SPEC_OPS[op_id]
        assert (spec_method, path) == (method, "/v1/workspaces/{workspace_id}" + suffix)
        assert "x-sortyard-status" not in op
        assert set(op["x-sortyard-roles"]) == roles
        assert {r for s in op["security"] for r in next(iter(s.values()))} == roles
        assert list(op["responses"]["200"]["content"]) == [media]
        table = permissions.OPERATIONS[op_id]
        assert (table.method, table.path, set(table.roles)) == (method, path, roles)
    # The operations permissions.py marks streaming (never a view's JSON binding) are exactly
    # those the spec answers as an event stream.
    streams = {
        op_id
        for op_id, (_, _, op) in SPEC_OPS.items()
        if "text/event-stream" in op.get("responses", {}).get("200", {}).get("content", {})
    }
    assert streams == permissions.STREAMING


@requires_postgres
def test_the_event_stream_answers_as_declared(api: Api) -> None:
    """CASE 6: an opened stream answers 200 text/event-stream with frames whose data is an
    Event (event.schema.json), and its refusals are the declared problems."""
    r = api.call("GET", f"/v1/workspaces/{WS}/events/stream?after_seq=0", "notifier")
    assert r.status == 200
    check_response("streamEvents", r)
    frames = [f for f in r.body.split("\n\n") if f.startswith("id: ")]
    assert frames, r.body
    event = REGISTRY.get_or_retrieve("https://sortyard.ai/spec/event.schema.json").value
    for frame in frames:
        ident, data = frame.split("\n")
        doc = json.loads(data.removeprefix("data: "))
        assert ident == f"id: {doc['seq']}"
        jsonschema.Draft202012Validator(
            {"$ref": event.contents["$id"]}, registry=REGISTRY
        ).validate(doc)
    for query in ("after_seq=x", "after_seq=-1"):
        bad = api.call("GET", f"/v1/workspaces/{WS}/events/stream?{query}", "admin")
        assert bad.status == 400, query
        check_response("streamEvents", bad)
    listed = api.call("GET", f"/v1/workspaces/{WS}/events?limit=1", "viewer")
    check_response("listEvents", listed)
    assert listed.body["next_cursor"]
