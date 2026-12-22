"""The §7 permission matrix, enforced in code (design draft §7; spec/openapi.json).

Every operation the API service routes is declared here with the roles that may invoke it —
the operation's ``x-sortyard-roles`` in the OpenAPI spec — and its capability
(``x-sortyard-capability``). tests/test_api_contract.py holds this table to the spec, so the
code and the contract cannot drift. A role outside an operation's set is refused (403) before
anything is read; scope rules the role set cannot express (a build worker's own stage run, a
sensor's own project) are enforced by the handlers.

Roles: operator accounts carry their RoleBinding role (admin, operator, viewer, filer; §3.9);
service-account tokens carry an agent role (conductor, build-worker, sensor, grooming-agent,
notifier).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

HUMAN_ROLES = ("admin", "operator", "viewer", "filer")
AGENT_ROLES = ("conductor", "build-worker", "sensor", "grooming-agent", "notifier")
ROLES = HUMAN_ROLES + AGENT_ROLES

#: The queue-poisoning pair (§7): no token may hold both.
CREATE_AND_CLAIM = frozenset({"task.create", "task.claim"})


@dataclass(frozen=True)
class Operation:
    operation_id: str
    method: str
    #: The spec's path template, e.g. ``/v1/workspaces/{workspace_id}/tasks/{task_id}``.
    path: str
    roles: frozenset[str]
    capability: str | None

    @property
    def pattern(self) -> re.Pattern[str]:
        return re.compile(
            "^" + re.sub(r"\\{(\w+)\\}", r"(?P<\1>[^/]+)", re.escape(self.path)) + "$"
        )


def _op(
    operation_id: str, method: str, path: str, roles: str, capability: str | None = None
) -> Operation:
    return Operation(
        operation_id,
        method,
        "/v1/workspaces/{workspace_id}" + path,
        frozenset(roles.split()),
        capability,
    )


#: The operations that answer a stream (text/event-stream), not one JSON document: never a
#: saved view's binding, which the console reads whole as JSON (sortyard.console.views and
#: console/scripts/operations.py take only JSON reads).
STREAMING = frozenset({"streamEvents"})


_OPERATIONS = [
    # The token's own workspace, role and scope: outside the workspace path, because the
    # token names its workspace.
    Operation("getSession", "GET", "/v1/session", frozenset(ROLES), None),
    # A filer token exchanges itself for a fresh one of the same binding; the old one is
    # not revoked and lives until its own expiry (SY-DEC-035). No other role renews:
    # operators sign in again.
    Operation("renewSession", "POST", "/v1/session/renew", frozenset({"filer"}), None),
    # Work: the kernel's tracker view (HARNESS-V3 §3.2). Reads of the projection and one
    # request; nothing here writes item state (admission creates an item with none).
    _op(
        "listItemProjects",
        "GET",
        "/item-projects",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "getProjectQueue",
        "GET",
        "/projects/{project_id}/queue",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "listProjectAsks",
        "GET",
        "/projects/{project_id}/asks",
        "admin operator viewer conductor grooming-agent",
    ),
    # The pickup preview (I96): what the scheduler grants next in a project, and why each
    # queued item waits. A read; the project is a query parameter.
    _op(
        "getPickupPreview",
        "GET",
        "/pickup-preview",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "listItems",
        "GET",
        "/projects/{project_id}/items",
        "admin operator viewer conductor grooming-agent",
    ),
    # A project's throughput (owner intent I96), computed from its item runs on each call.
    _op("getItemThroughput", "GET", "/item-throughput", "admin operator viewer conductor"),
    # Merges per busy lane-hour per lane (I119), computed from the ledger on each call.
    _op("getLaneRate", "GET", "/lane-rate", "admin operator viewer conductor"),
    # What each project's Jobs used in a period, by stage (sy-usage-totals, I99).
    _op("getUsage", "GET", "/usage", "admin operator viewer"),
    # Hand actions per merged item (FIX-CHECKLIST class 6), the exit report's count.
    _op(
        "getProjectHandActions",
        "GET",
        "/projects/{project_id}/hand-actions",
        "admin operator viewer conductor",
    ),
    _op(
        "getItemTimeline",
        "GET",
        "/items/{item_id}/timeline",
        "admin operator viewer filer conductor grooming-agent",
    ),
    _op(
        "listItemRuns",
        "GET",
        "/items/{item_id}/runs",
        "admin operator viewer filer conductor grooming-agent",
    ),
    # Stays across one project's items, newest first (sy-api-runs): no stay's detail (R7).
    _op(
        "listRuns",
        "GET",
        "/runs",
        "admin operator viewer filer conductor grooming-agent",
    ),
    _op(
        "getItemFindings",
        "GET",
        "/items/{item_id}/findings",
        "admin operator viewer filer conductor grooming-agent",
    ),
    _op(
        "getItemLog",
        "GET",
        "/items/{item_id}/log",
        "admin operator viewer filer conductor grooming-agent",
    ),
    _op(
        "getItem", "GET", "/items/{item_id}", "admin operator viewer filer conductor grooming-agent"
    ),
    _op("requestItemChange", "POST", "/items/{item_id}/requests", "admin operator"),
    # The item's requests with their delivery marks (sy-asks-inbox): a read of records kept.
    _op("listItemRequests", "GET", "/items/{item_id}/requests", "admin operator viewer"),
    # The operator drain (sy-operator-drain): no new worker Job until resume. Who may start and
    # resume it is the decision policy's (cause drain) as well; any reader sees whether it is quiet.
    _op("getDrain", "GET", "/drain", "admin operator viewer"),
    _op("startDrain", "POST", "/drain", "admin operator"),
    _op("resumeDrain", "POST", "/drain/resume", "admin operator"),
    # A queued item's inputs amended in place (P5, migration 0022).
    _op("amendItem", "POST", "/items/{item_id}/inputs", "admin operator"),
    # Admission (HARNESS-V3 §3.5 step 4): the one way an item enters the kernel.
    _op("admitItem", "POST", "/items", "admin operator grooming-agent"),
    # A prompt run as a non-code item, its spec built here (sy-adhoc-job-endpoint).
    _op("createAdhocJob", "POST", "/adhoc-jobs", "admin operator"),
    # The backlog (SY-DEC-021): entries written, ranked and read before they are admitted.
    _op(
        "listBacklog",
        "GET",
        "/projects/{project_id}/backlog",
        "admin operator viewer filer conductor grooming-agent",
    ),
    _op("createBacklogEntry", "POST", "/backlog", "admin operator filer grooming-agent"),
    _op(
        "getBacklogEntry",
        "GET",
        "/backlog/{backlog_entry_id}",
        "admin operator viewer filer conductor grooming-agent",
    ),
    _op("updateBacklogEntry", "PATCH", "/backlog/{backlog_entry_id}", "admin operator"),
    _op("rankBacklogEntry", "POST", "/backlog/{backlog_entry_id}/rank", "admin operator"),
    _op("dropBacklogEntry", "POST", "/backlog/{backlog_entry_id}/drop", "admin operator"),
    _op("admitBacklogEntry", "POST", "/backlog/{backlog_entry_id}/admit", "admin operator"),
    # Which provider, model and effort each stage runs on. Stored and served only: worker Jobs
    # do not read it yet, so every stage reads back applied: false. Writing it decides which
    # credentials and spend every Job uses, so it is admin's alone, like createSecret.
    _op("getProviderConfig", "GET", "/provider-config", "admin operator viewer conductor"),
    _op("updateProviderConfig", "PUT", "/provider-config/{stage}", "admin"),
    # The workspace's model credentials (sortyard.secrets), write-only: a list never carries a
    # value, and setCredential is admin's alone, like createSecret. removeCredential is admin's,
    # and an operator's for a subscription (byos) only: the handler refuses an operator any
    # other source (SY-DEC-033).
    # Console views (owner intent I96): the workspace's stored views and the built-in ones.
    _op("listViews", "GET", "/views", "admin operator viewer"),
    _op("getView", "GET", "/views/{view_id}", "admin operator viewer"),
    _op("saveView", "PUT", "/views/{view_id}", "admin operator"),
    # Requests for a view (sy-api-view-requests-v2): filed by those who save views, read by
    # every member role; answered by the kernel's view agent through the store, not here.
    _op("listViewRequests", "GET", "/view-requests", "admin operator viewer"),
    _op("createViewRequest", "POST", "/view-requests", "admin operator"),
    _op("getViewRequest", "GET", "/view-requests/{request_id}", "admin operator viewer"),
    # Connections (the connector registry, ROADMAP-2026-12-11): read by every member role,
    # written by admins (a project-confined admin within its project only).
    _op("listConnections", "GET", "/connections", "admin operator viewer"),
    _op("putConnection", "PUT", "/connections/{connection_id}", "admin"),
    _op("deleteConnection", "DELETE", "/connections/{connection_id}", "admin"),
    # Budgets (SY-DEC-029 (5)): read by every member role, written by admins (a
    # project-confined admin its own project's only, SY-DEC-021).
    _op("listBudgets", "GET", "/budgets", "admin operator viewer"),
    _op("putBudget", "PUT", "/budgets/{budget_id}", "admin"),
    _op("deleteBudget", "DELETE", "/budgets/{budget_id}", "admin"),
    # Notification addresses (SY-DEC-042 Build entry 2, sortyard.api.notify): a person's own
    # bindings and preferences through their session; the notifier machine role claims bind
    # deliveries, records their outcomes and submits the verified answers to them.
    _op("listNotifyChannels", "GET", "/notify/channels", "admin operator viewer"),
    _op("listAddressBindings", "GET", "/notify/bindings", "admin operator viewer"),
    _op("startAddressBinding", "POST", "/notify/bindings", "admin operator viewer"),
    _op(
        "acceptAddressBinding",
        "POST",
        "/notify/bindings/{binding_id}/accept",
        "admin operator viewer",
    ),
    _op("removeAddressBinding", "DELETE", "/notify/bindings/{binding_id}", "admin operator viewer"),
    _op(
        "redeemBindingLink",
        "POST",
        "/notify/links/{notification_id}/redeem",
        "admin operator viewer",
    ),
    _op(
        "getNotifyPreferences",
        "GET",
        "/notify/preferences/{principal_id}",
        "admin operator viewer",
    ),
    _op(
        "setNotifyPreferences",
        "PUT",
        "/notify/preferences/{principal_id}",
        "admin operator viewer",
    ),
    _op("claimDeliveries", "POST", "/notify/deliveries/claim", "notifier"),
    _op(
        "recordDeliveryOutcome",
        "POST",
        "/notify/deliveries/{delivery_id}/outcome",
        "notifier",
    ),
    _op("submitNotificationAnswer", "POST", "/notify/answers", "notifier"),
    # The Event Ledger (SY-DEC-042 (5).2, sortyard.api.events): read and followed by the
    # workspace's members, the conductor and the notification dispatcher (notifier).
    _op("listEvents", "GET", "/events", "admin operator viewer conductor notifier"),
    _op("streamEvents", "GET", "/events/stream", "admin operator viewer conductor notifier"),
    # The definition registry (SY-DEC-040): the item state table and the decision policy of
    # the workspace or a project. Read by viewers; checked and adopted by operators; the
    # image's default has no write.
    _op("getEffectiveDefinition", "GET", "/definitions/{kind}", "admin operator viewer"),
    _op("getDefaultDefinition", "GET", "/definitions/{kind}/default", "admin operator viewer"),
    _op("listDefinitionVersions", "GET", "/definitions/{kind}/versions", "admin operator viewer"),
    _op(
        "getDefinitionVersion",
        "GET",
        "/definitions/{kind}/versions/{version}",
        "admin operator viewer",
    ),
    # Outcomes per pinned version (sy-tuning-promotion-v2): the eval verdicts of the items
    # pinned to one version, read by those who read evals and their runs.
    _op(
        "getDefinitionVersionOutcomes",
        "GET",
        "/definitions/{kind}/versions/{version}/outcomes",
        "admin operator viewer conductor",
    ),
    _op("adoptDefinitionVersion", "POST", "/definitions/{kind}/versions", "admin operator"),
    _op("checkDefinition", "POST", "/definitions/{kind}/check", "admin operator"),
    # Evals (§3.8; sy-eval-runner-v2): versioned definitions proposed by operators and read by
    # viewers and the conductor; a run is requested by an operator or the conductor and recorded
    # by the Eval Runner (sortyard.services.eval_runner), never by the API.
    _op("listEvals", "GET", "/evals", "admin operator viewer conductor"),
    _op("createEval", "POST", "/evals", "admin operator"),
    _op("getEval", "GET", "/evals/{eval_id}", "admin operator viewer conductor"),
    _op("listEvalVersions", "GET", "/evals/{eval_id}/versions", "admin operator viewer conductor"),
    _op("proposeEvalVersion", "POST", "/evals/{eval_id}/versions", "admin operator"),
    _op(
        "getEvalVersion",
        "GET",
        "/evals/{eval_id}/versions/{version}",
        "admin operator viewer conductor",
    ),
    _op("createEvalRun", "POST", "/evals/{eval_id}/runs", "admin operator conductor", "eval.run"),
    _op("listEvalRuns", "GET", "/eval-runs", "admin operator viewer conductor"),
    _op("getEvalRun", "GET", "/eval-runs/{eval_run_id}", "admin operator viewer conductor"),
    _op("listCredentials", "GET", "/credentials", "admin operator viewer"),
    _op("setCredential", "PUT", "/credentials/{source}/{provider}/{name}", "admin"),
    _op("removeCredential", "DELETE", "/credentials/{source}/{provider}/{name}", "admin operator"),
    # A principal's own model credentials (SY-DEC-028 (2).4): its owner's alone, whatever the
    # role (the handler refuses another principal's, 403 not_owner); never a viewer's.
    _op(
        "listPersonalCredentials",
        "GET",
        "/principals/{principal_id}/credentials",
        "admin operator",
    ),
    _op(
        "setPersonalCredential",
        "PUT",
        "/principals/{principal_id}/credentials/{provider}/{kind}/{name}",
        "admin operator",
    ),
    _op(
        "removePersonalCredential",
        "DELETE",
        "/principals/{principal_id}/credentials/{provider}/{kind}/{name}",
        "admin operator",
    ),
    # The workspace's members (SY-DEC-028 (2).3): any person role lists them; a change of role
    # or a removal is an admin's (an owner or admin session), under the rules
    # sortyard.principals holds (never above the changer's role, never the last owner).
    _op("listMembers", "GET", "/members", "admin operator viewer"),
    _op("changeMemberRole", "PATCH", "/members/{principal_id}", "admin"),
    _op("removeMember", "DELETE", "/members/{principal_id}", "admin"),
    # credential_pin and credential_kind (SY-DEC-028 (3)): a stage's is an admin's, as its
    # provider configuration is; an item's is whoever changes the item's work.
    _op("updateStageCredentialSetting", "PUT", "/credential-settings/{stage}", "admin"),
    _op(
        "updateItemCredentialSetting",
        "PUT",
        "/items/{item_id}/credential-settings",
        "admin operator",
    ),
    # Subscriptions (Settings > Subscriptions; owner intents I96, I106): each subscription
    # credential's state, and the Claude Code and Codex sign-ins. A workspace-wide admin or
    # operator signs a subscription in (SY-DEC-033); a project-confined token is refused. A
    # sign-in writes a workspace-shared credential: a session of role=member is refused it, as
    # setCredential (SY-DEC-028 (2).4; the handlers check the workspace role).
    _op("listSubscriptions", "GET", "/subscriptions", "admin operator viewer"),
    _op("startCodexSignIn", "POST", "/credentials/byos/codex/sign-in", "admin operator"),
    _op("pollCodexSignIn", "GET", "/credentials/byos/codex/sign-in/{flow_id}", "admin operator"),
    _op(
        "cancelCodexSignIn", "DELETE", "/credentials/byos/codex/sign-in/{flow_id}", "admin operator"
    ),
    _op("startClaudeSignIn", "POST", "/credentials/byos/claude/sign-in", "admin operator"),
    _op("pollClaudeSignIn", "GET", "/credentials/byos/claude/sign-in/{flow_id}", "admin operator"),
    _op(
        "submitClaudeSignIn", "POST", "/credentials/byos/claude/sign-in/{flow_id}", "admin operator"
    ),
    _op(
        "cancelClaudeSignIn",
        "DELETE",
        "/credentials/byos/claude/sign-in/{flow_id}",
        "admin operator",
    ),
    # Work: tasks (§3.3)
    _op("listTasks", "GET", "/tasks", "admin operator viewer conductor grooming-agent"),
    _op("createTask", "POST", "/tasks", "admin operator sensor grooming-agent", "task.create"),
    _op("getTask", "GET", "/tasks/{task_id}", "admin operator viewer conductor grooming-agent"),
    _op("updateTask", "PATCH", "/tasks/{task_id}", "admin operator grooming-agent", "task.groom"),
    _op(
        "markTaskReady",
        "POST",
        "/tasks/{task_id}/ready",
        "admin operator grooming-agent",
        "task.groom",
    ),
    _op("claimTask", "POST", "/tasks/{task_id}/claim", "conductor", "task.claim"),
    _op("advanceTask", "POST", "/tasks/{task_id}/advance", "conductor", "task.advance"),
    _op("handBackTask", "POST", "/tasks/{task_id}/hand-back", "conductor", "task.hand_back"),
    _op(
        "blockTask",
        "POST",
        "/tasks/{task_id}/block",
        "admin operator conductor grooming-agent",
        "task.block",
    ),
    _op(
        "unblockTask",
        "POST",
        "/tasks/{task_id}/unblock",
        "admin operator conductor grooming-agent",
        "task.block",
    ),
    _op("cancelTask", "POST", "/tasks/{task_id}/cancel", "admin operator", "task.cancel"),
    _op("requeueTask", "POST", "/tasks/{task_id}/requeue", "admin operator", "task.requeue"),
    _op(
        "listTaskDecisionLog",
        "GET",
        "/tasks/{task_id}/decision-log",
        "admin operator viewer conductor grooming-agent",
    ),
    # Work: decisions (§3.3)
    _op("listDecisions", "GET", "/decisions", "admin operator viewer conductor"),
    _op("createDecision", "POST", "/decisions", "admin operator conductor", "decision.create"),
    _op("getDecision", "GET", "/decisions/{decision_id}", "admin operator viewer conductor"),
    _op(
        "answerDecision",
        "POST",
        "/decisions/{decision_id}/answer",
        "admin operator",
        "decision.answer",
    ),
    # Tuning: lanes (§3.4)
    _op("listLanes", "GET", "/lanes", "admin operator viewer conductor"),
    _op("createLane", "POST", "/lanes", "admin operator", "lane.edit"),
    _op("getLane", "GET", "/lanes/{lane_id}", "admin operator viewer conductor"),
    _op("updateLane", "PATCH", "/lanes/{lane_id}", "admin operator", "lane.edit"),
    _op("deleteLane", "DELETE", "/lanes/{lane_id}", "admin operator", "lane.edit"),
    # Policies (§3.5, §3.6): read paths, and edits by operator accounts
    _op("listPolicies", "GET", "/policies", "admin operator viewer conductor"),
    _op("createPolicy", "POST", "/policies", "admin operator", "policy.edit"),
    _op("getPolicy", "GET", "/policies/{policy_id}", "admin operator viewer conductor"),
    _op(
        "listPolicyVersions",
        "GET",
        "/policies/{policy_id}/versions",
        "admin operator viewer conductor",
    ),
    _op(
        "proposePolicyVersion",
        "POST",
        "/policies/{policy_id}/versions",
        "admin operator",
        "policy.edit",
    ),
    _op(
        "getPolicyVersion",
        "GET",
        "/policies/{policy_id}/versions/{version}",
        "admin operator viewer conductor",
    ),
    _op(
        "listPrioritizationPolicies",
        "GET",
        "/prioritization-policies",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "getPrioritizationPolicy",
        "GET",
        "/prioritization-policies/{prioritization_policy_id}",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "listPrioritizationPolicyVersions",
        "GET",
        "/prioritization-policies/{prioritization_policy_id}/versions",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "getPrioritizationPolicyVersion",
        "GET",
        "/prioritization-policies/{prioritization_policy_id}/versions/{version}",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "listSequencingPolicies",
        "GET",
        "/sequencing-policies",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "getSequencingPolicy",
        "GET",
        "/sequencing-policies/{sequencing_policy_id}",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "listSequencingPolicyVersions",
        "GET",
        "/sequencing-policies/{sequencing_policy_id}/versions",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "getSequencingPolicyVersion",
        "GET",
        "/sequencing-policies/{sequencing_policy_id}/versions/{version}",
        "admin operator viewer conductor grooming-agent",
    ),
    # Evidence: the DecisionLog (§3.8) and findings
    _op(
        "listDecisionLog",
        "GET",
        "/decision-log",
        "admin operator viewer conductor grooming-agent",
    ),
    _op(
        "getDecisionLogEntry",
        "GET",
        "/decision-log/{decision_log_id}",
        "admin operator viewer conductor grooming-agent",
    ),
    _op("createAlert", "POST", "/alerts", "conductor sensor", "finding.file"),
    # Pipeline: a build worker's two calls, the Integrator instruction (§3.7a)
    _op(
        "getStageRunContextPacket",
        "GET",
        "/stage-runs/{stage_run_id}/context-packet",
        "admin operator viewer conductor build-worker",
    ),
    _op(
        "submitStageRunResult",
        "POST",
        "/stage-runs/{stage_run_id}/result",
        "build-worker",
        "stage_run.submit",
    ),
    _op(
        "instructIntegrator",
        "POST",
        "/integrators/{integrator_id}/landings",
        "conductor",
        "integrator.instruct",
    ),
    # Admin: role bindings and service-account tokens (§3.9, §7)
    _op("createRoleBinding", "POST", "/role-bindings", "admin", "role_binding.edit"),
    _op(
        "issueServiceAccountToken",
        "POST",
        "/role-bindings/{role_binding_id}/tokens",
        "admin",
        "token.issue",
    ),
    # Access management (sortyard.api.tokens): the bindings and a binding's live tokens, any
    # person role (read only); the revoke of one, an admin's only. Never the token or its hash.
    _op("listRoleBindings", "GET", "/role-bindings", "admin operator viewer"),
    _op(
        "listRoleBindingTokens",
        "GET",
        "/role-bindings/{role_binding_id}/tokens",
        "admin operator viewer",
    ),
    _op(
        "revokeToken",
        "DELETE",
        "/role-bindings/{role_binding_id}/tokens/{token_id}",
        "admin",
        "token.revoke",
    ),
    # A break-glass operator token for an operator-role binding, an admin's (the CLI's
    # --issue-operator-token rules: names the accountable human, never a disabled operator).
    _op(
        "issueOperatorToken",
        "POST",
        "/role-bindings/{role_binding_id}/operator-tokens",
        "admin",
        "token.issue",
    ),
]

OPERATIONS: dict[str, Operation] = {op.operation_id: op for op in _OPERATIONS}


def capabilities(role: str) -> frozenset[str]:
    """The role's column of the matrix: every capability of an operation it may invoke."""
    return frozenset(
        op.capability for op in OPERATIONS.values() if role in op.roles and op.capability
    )


def roles_with(capability: str) -> frozenset[str]:
    """Every role holding ``capability``."""
    return frozenset(
        r for op in OPERATIONS.values() if op.capability == capability for r in op.roles
    )
