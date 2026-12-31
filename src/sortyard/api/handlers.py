"""One function per routed operation of spec/openapi.json (see ``permissions.OPERATIONS``).

By the time a handler runs, the caller is authenticated, its role is in the operation's
``x-sortyard-roles`` and its token belongs to the path's workspace; the handler runs inside one
transaction. Handlers enforce what the role set cannot: the scope a token is confined to (a
build worker's stage run; the project of a sensor, a grooming agent or a project-scoped
operator account, which reaches no workspace-wide object), the origin a sensor or grooming
agent may file under, the objects' state machines (§3.3), and the §3 schemas in full (the
generated models' structure plus every value constraint, via ``sortyard.models.schema``).
Every mutation writes an AuditLog entry and a ledger Event.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import os
import re
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from psycopg import IsolationLevel, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard import definitions, models, principals, providers, redaction
from sortyard.api import auth, store
from sortyard.api.auth import Principal
from sortyard.api.store import ApiError, Conn, Doc, conflict, forbidden, not_found, unprocessable
from sortyard.api.subscription_ports import ClaudeChannel, CodexIssuer
from sortyard.engine import EngineUnavailable, WorkflowFailed, WorkflowNotFound
from sortyard.kernel import admission, asks, capabilities, ledger, scheduler, states
from sortyard.kernel import policy as policies
from sortyard.kernel import scope as scopes
from sortyard.kernel.capabilities import Lane, branch_name
from sortyard.kernel.item import (
    FIX_ROUNDS_SPENT,
    GRANTED_HELD,
    INPUT_SIGNAL,
    ITEM_WORKFLOW,
    NEED,
    NEW_HEAD,
    NO_PROGRESS,
    PERSON_OWNER,
    RECHECK,
    workflow_id,
)
from sortyard.kernel.preflight import CAPACITY_NEED
from sortyard.kernel.states import (
    UNKNOWN_NEED,
    StateTable,
    merged_states,
    shipped,
    with_checking_limit,
    with_history_limit,
)
from sortyard.kernel.store import (
    LOG_PAGE,
    LOG_SELF,
    LOG_TRUNCATED,
    inputs_ready,
    latest_input,
    log_dispatch,
    longest_check,
    merged_of,
    open_stay_keys,
    pin_requests_ready,
    pins_ready,
    read_log,
    scope_of,
    scope_ready,
    stay_log,
)
from sortyard.models import schema
from sortyard.report.exit_report import cutoff, hand_actions
from sortyard.secrets import CredentialStore, slots
from sortyard.telemetry import item_trace_id

SignalItem = Callable[[str, str, Any], None]


@dataclass(frozen=True)
class Kernel:
    """What admission needs beyond the database: the lanes this deployment runs, and how to
    start an item's workflow (tenant, item, risk tier, the state table it runs on for its
    life). `start_item` raises `ValueError` when the item's workflow was started before."""

    lanes: Mapping[str, Lane]
    start_item: Callable[[str, str, str, StateTable], None]
    #: Opens a connection of its own, to commit an item's pin before its start; None: the
    #: pin is not kept (a retry after a lost start then resolves again).
    connect: Callable[[], Conn] | None = None
    #: The workflow markers a start made now carries (`sortyard.kernel.item.MERGE_GATE`, ...):
    #: kept with the pin, so a retry the installation would start otherwise is refused.
    markers: Callable[[], Mapping[str, Any]] = lambda: {}
    #: The start the engine kept for an item (tenant, item): `{"table": <record>, "markers":
    #: {...}}`, or None when none was taken (`sortyard.kernel.item.started_run`). A retry of an
    #: ambiguous start reads it and reconciles with it instead of starting again; None here:
    #: the engine cannot be read back, a retry sends its start again, and one the engine
    #: refuses as started already is refused (409 unreadable_start), nothing committed.
    started: Callable[[str, str], Mapping[str, Any] | None] | None = None
    #: The commit a ref names in a repository now (repository, ref), as the kernel service reads
    #: it, or None when it names none (`sortyard.kernel.command_ref`): what a command item is
    #: admitted at (sy-command-runs). None here: no command item is admitted.
    resolve_ref: Callable[[str, str], str | None] | None = None


@dataclass
class Request:
    conn: Conn
    principal: Principal
    workspace_id: str
    params: dict[str, str]
    query: dict[str, str]
    body: Any = None
    #: The body as it came, for a handler that must read its numbers exactly (a budget's money
    #: limit: `body` holds a JSON fraction as a float).
    raw_body: bytes = b""
    token_ttl_seconds: int = auth.DEFAULT_TTL_SECONDS
    #: Delivers a signal to a workflow (workflow id, signal name, payload); None when the
    #: service runs without an engine.
    signal_item: SignalItem | None = None
    #: None when the service runs without an engine or without lane capability files.
    kernel: Kernel | None = None
    #: The credential store (sortyard.secrets) and the workspace it belongs to; None when the
    #: service runs without one.
    credentials: CredentialAccess | None = None
    #: Run in order once the handler's transaction has committed (the router does): what must
    #: not be seen before what the handler wrote is (a workflow signal after an input version).
    after_commit: list[Callable[[], None]] = field(default_factory=list)
    #: Opens another connection to the database, for what must commit before the request's
    #: own transaction does (a shared credential's ownership, before its value is written).
    connect: Callable[[], Conn] | None = None
    #: The query parameters given with an empty value (`claims=`), which `query` leaves out: a
    #: handler that must tell an empty value from an omitted one reads it here.
    blank: frozenset[str] = frozenset()
    #: The browser sign-in's adapter (`sortyard.api.signin.SignIn.provider`), whose step-up
    #: rule (`sortyard.auth.stepup.available`) operations needing a fresh factor check
    #: against; None when browser sign-in is off.
    step_up_provider: Any = None
    #: The request's headers, as sent (a handler reads one by name in any casing).
    headers: Mapping[str, str] = field(default_factory=dict)

    @property
    def actor(self) -> Doc:
        return self.principal.actor


@dataclass(frozen=True)
class CredentialAccess:
    """How the credential operations reach the installation's credential store."""

    #: Opens the store (once; later calls answer the same one). Raises CredentialStoreError.
    open: Callable[[], CredentialStore]
    #: The workspace the credentials belong to; None: none is configured (every credential
    #: operation answers 503).
    workspace: str | None = None
    #: The Codex issuer the subscription sign-in reaches (subscriptions.py); None: the
    #: Codex sign-in operations answer 503.
    codex: CodexIssuer | None = None
    #: The API's side of the Claude sign-in channel; None: no sign-in image is configured
    #: (kernel.signIn.image), and startClaudeSignIn answers 503.
    claude: ClaudeChannel | None = None


@dataclass
class Reply:
    status: int
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)


Handler = Callable[[Request], Reply]
HANDLERS: dict[str, Handler] = {}


def handles(operation_id: str) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        HANDLERS[operation_id] = fn
        return fn

    return register


# --- shared checks --------------------------------------------------------------------------


def validate(model: type[models.Model], doc: Any, workspace_id: str) -> Doc:
    """The document as its full §3 JSON Schema accepts it (422 otherwise): the generated
    model's structure and every value constraint the model cannot express (bounds, patterns,
    if/then rules) — nothing is stored that the spec's schemas would reject."""
    if not isinstance(doc, dict):
        raise unprocessable("the body must be a JSON object")
    try:
        decoded = model.from_dict(doc)
    except models.ModelError as exc:
        raise unprocessable(str(exc)) from None
    violations = schema.errors(model, doc)
    if violations:
        raise unprocessable("; ".join(violations), "schema")
    for key in ("id", "workspace_id"):
        store.check_id(doc.get(key, ""), f"{key} is not a valid id")
    if doc["workspace_id"] != workspace_id:
        raise unprocessable("workspace_id must be the workspace in the path", "wrong_workspace")
    return decoded.to_dict()


def object_body(req: Request) -> Doc:
    if not isinstance(req.body, dict):
        raise unprocessable("the body must be a JSON object")
    return req.body


def closed(body: Doc, allowed: set[str], required: Iterable[str] = ()) -> None:
    unknown = set(body) - allowed
    if unknown:
        raise unprocessable(f"unknown properties: {sorted(unknown)}")
    missing = set(required) - set(body)
    if missing:
        raise unprocessable(f"required properties missing: {sorted(missing)}")


def non_empty_string(body: Doc, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value:
        raise unprocessable(f"{key} must be a non-empty string")
    return value


def in_project_scope(principal: Principal, project_id: Any) -> None:
    """A project-confined token (sensor, grooming agent, project-scoped operator) acts only
    in its own project."""
    if principal.project_id is not None and project_id != principal.project_id:
        raise forbidden(
            f"this token is confined to project {principal.project_id!r}", "project_scope"
        )


def workspace_wide(principal: Principal, what: str) -> None:
    """Workspace-wide objects (lanes, workspace or cross-project policies, workspace-wide
    credentials) are out of reach of a project-confined token."""
    if principal.project_id is not None:
        raise forbidden(
            f"this token is confined to project {principal.project_id!r}: {what} reaches beyond it",
            "project_scope",
        )


def task_project(conn: Conn, workspace_id: str, task_id: Any) -> str | None:
    if not isinstance(task_id, str):
        return None
    task = store.get(conn, "task", workspace_id, task_id)
    return None if task is None else task.get("project_id")


def stage_run_project(conn: Conn, workspace_id: str, run: Doc) -> str | None:
    """The project a stage run works for: its chain's task's project."""
    chain = store.get(conn, "chain", workspace_id, str(run.get("chain_id", "")))
    return None if chain is None else task_project(conn, workspace_id, chain.get("task_id"))


def project_tasks_clause(principal: Principal, workspace_id: str) -> tuple[str, list[Any]] | None:
    """For a project-confined caller, the SQL condition keeping rows whose task_id is a task
    of its project."""
    if principal.project_id is None:
        return None
    return (
        "task_id IN (SELECT id FROM sortyard.task WHERE workspace_id = %s AND project_id = %s)",
        [workspace_id, principal.project_id],
    )


def scoped_project_filter(principal: Principal, requested: str | None) -> str | None:
    """A list's project filter: a project-confined caller sees its own project only."""
    if principal.project_id is None:
        return requested
    if requested is not None and requested != principal.project_id:
        raise forbidden(
            f"this token is confined to project {principal.project_id!r}", "project_scope"
        )
    return principal.project_id


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7386 JSON merge patch."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result


def listing(req: Request, table: str, filters: Mapping[str, str | None], **kw: Any) -> Reply:
    paging = store.Page.parse(req.query)
    return Reply(200, store.page(req.conn, table, req.workspace_id, filters, paging, **kw))


def found(doc: Doc | None, kind: str, oid: str) -> Doc:
    if doc is None:
        raise not_found(kind, oid)
    return doc


# --- tasks (§3.3) -------------------------------------------------------------------------

TASK_STATES = ("backlog", "todo", "claimed", "in_progress", "in_review", "merging", "done")
SIDE_STATES = ("blocked", "handed_back", "cancelled")
TERMINAL = ("done", "cancelled")
ACTIVE_CHAIN = ("running", "stalled")
# Fields only the transitions write: a groom (updateTask) may not touch them.
TRANSITION_FIELDS = {
    "id",
    "workspace_id",
    "project_id",
    "origin",
    "state",
    "stage",
    "chain_id",
    "blocked_reason",
    "handback_reason",
    "handback_evidence",
    "self_heal_id",
    "sequence",
}
# Transition fields a new task may not carry: it has no chain, block or hand-back yet.
CREATION_REFUSED = TRANSITION_FIELDS - {
    "id",
    "workspace_id",
    "project_id",
    "origin",
    "state",
    "sequence",
}
# Forward moves of the §3.3 state machine the conductor makes with advanceTask.
ADVANCES = {
    "claimed": {"in_progress"},
    "in_progress": {"in_progress", "in_review"},
    "in_review": {"in_progress", "merging"},
    "merging": {"done"},
}
# The origin a project-confined agent files under.
ORIGIN_FOR = {"sensor": "sensor", "grooming-agent": "grooming"}


def load_task(req: Request, *, lock: bool = False) -> Doc:
    tid = req.params["task_id"]
    doc = found(store.get(req.conn, "task", req.workspace_id, tid, lock=lock), "task", tid)
    in_project_scope(req.principal, doc.get("project_id"))
    return doc


def save_task(
    req: Request,
    before: Doc,
    after: Doc,
    transition: str,
    *,
    reason: str | None = None,
    facts: Doc | None = None,
    refs: tuple[str, ...] = (),
) -> Doc:
    after = validate(models.Task, after, req.workspace_id)
    store.replace(req.conn, "task", after)
    return store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "task",
        after["id"],
        action="update",
        transition=transition,
        before=before,
        after=after,
        reason=reason,
        facts=facts,
        refs=refs,
    )


def set_chain_state(req: Request, chain_id: str | None, state: str, transition: str) -> None:
    if not chain_id:
        return
    chain = store.get(req.conn, "chain", req.workspace_id, chain_id, lock=True)
    if chain is None or chain.get("state") not in ACTIVE_CHAIN:
        return
    after = {**chain, "state": state, "finished_at": store.now()}
    store.replace(req.conn, "chain", after)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "chain",
        chain_id,
        action="update",
        transition=transition,
        before=chain,
        after=after,
    )


def decision_log(req: Request, task: Doc, decision: str, reasons: list[str], **inputs: Any) -> Doc:
    """A DecisionLog entry for a conductor decision made through the API, with its ledger
    event (linked both ways)."""
    entry_id = store.new_id("dl")
    event = store.append_event(
        req.conn,
        req.workspace_id,
        req.actor,
        "task",
        task["id"],
        f"decision_{decision}",
        facts={"decision": decision, "reason_codes": reasons},
        refs=[f"decision-log:{entry_id}"],
    )
    entry: Doc = {
        "id": entry_id,
        "workspace_id": req.workspace_id,
        "ts": event["ts"],
        "conductor_pass_id": store.new_id("api-pass"),
        "decision": decision,
        "task_id": task["id"],
        "reason_codes": reasons,
        "inputs": {
            "policy_versions": [],
            "queue_snapshot_hash": store.content_hash(task),
            **inputs,
        },
        "event_id": event["id"],
    }
    store.insert(req.conn, "decision_log", entry)
    return entry


@handles("listTasks")
def list_tasks(req: Request) -> Reply:
    q = req.query
    project = scoped_project_filter(req.principal, q.get("project_id"))
    state = q.get("state")
    if state is not None and state not in TASK_STATES + SIDE_STATES:
        raise store.bad_request(f"unknown state {state!r}")
    filters = {
        "project_id": project,
        "state": state,
        "milestone_id": q.get("milestone_id"),
        "lane_id": q.get("lane_id"),
    }
    extra = ("doc ->> 'origin' = %s", [q["origin"]]) if q.get("origin") else None
    return listing(req, "task", filters, extra=extra)


@handles("getTask")
def get_task(req: Request) -> Reply:
    return Reply(200, load_task(req))


@handles("createTask")
def create_task(req: Request) -> Reply:
    doc = validate(models.Task, req.body, req.workspace_id)
    role = req.principal.role
    if role in ORIGIN_FOR and doc["origin"] != ORIGIN_FOR[role]:
        raise forbidden(
            f"a {role} token files only origin {ORIGIN_FOR[role]!r} tasks", "origin_scope"
        )
    in_project_scope(req.principal, doc["project_id"])
    if doc["state"] not in ("backlog", "todo"):
        raise conflict("a task starts in backlog or todo", "initial_state")
    managed = sorted(set(doc) & CREATION_REFUSED)
    if managed:
        raise conflict(f"set by transitions, not at creation: {managed}", "transition_field")
    if not store.exists(req.conn, "project", req.workspace_id, doc["project_id"]):
        raise unprocessable(f"no project {doc['project_id']!r} in this workspace", "unknown_ref")
    if store.exists(req.conn, "task", req.workspace_id, doc["id"]):
        raise conflict(f"task {doc['id']!r} exists", "exists")
    store.insert(req.conn, "task", doc)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "task",
        doc["id"],
        action="create",
        transition="create",
        before=None,
        after=doc,
    )
    return Reply(201, doc)


@handles("updateTask")
def update_task(req: Request) -> Reply:
    patch = object_body(req)
    touched = sorted(set(patch) & TRANSITION_FIELDS)
    if touched:
        raise conflict(f"changed only by transitions: {touched}", "transition_field")
    before = load_task(req, lock=True)
    if before["state"] in TERMINAL:
        raise conflict(f"task is {before['state']}", "terminal")
    after = merge_patch(before, patch)
    save_task(req, before, after, "groom")
    return Reply(200, after)


@handles("markTaskReady")
def mark_task_ready(req: Request) -> Reply:
    before = load_task(req, lock=True)
    if before["state"] != "backlog":
        raise conflict(f"only a backlog task is made ready (task is {before['state']})", "state")
    missing = [k for k in ("lane_id", "workflow") if k not in before]
    if missing:
        raise conflict(
            f"not schedulable from its recorded state alone: no {', '.join(missing)}",
            "not_schedulable",
        )
    after = {**before, "state": "todo"}
    save_task(req, before, after, "ready")
    return Reply(200, after)


@handles("claimTask")
def claim_task(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"lane_id", "execution_binding_id"}, {"lane_id", "execution_binding_id"})
    lane_id = non_empty_string(body, "lane_id")
    binding_id = non_empty_string(body, "execution_binding_id")
    task = load_task(req, lock=True)
    if task["state"] != "todo":
        raise conflict(f"only a todo task is claimed (task is {task['state']})", "state")
    if "workflow" not in task:
        raise conflict("the task names no workflow to pin", "no_workflow")
    lane = found(store.get(req.conn, "lane", req.workspace_id, lane_id, lock=True), "lane", lane_id)
    binding = found(
        store.get(req.conn, "execution_binding", req.workspace_id, binding_id),
        "execution binding",
        binding_id,
    )
    if binding.get("task_id") != task["id"]:
        raise conflict("the execution binding is for another task", "binding_mismatch")
    if binding.get("state") != "bound":
        codes = [r.get("code", "?") for r in binding.get("unbound_reasons", [])]
        raise ApiError(409, "Conflict", f"unbound: {', '.join(codes)}", "unbound")
    eligible = lane.get("eligible_projects")
    if eligible and task["project_id"] not in eligible:
        raise conflict(f"lane {lane_id!r} does not take this project", "lane_ineligible")
    held = req.conn.execute(
        "SELECT count(*) FROM sortyard.chain WHERE workspace_id = %s AND lane_id = %s"
        " AND state = ANY(%s)",
        [req.workspace_id, lane_id, list(ACTIVE_CHAIN)],
    ).fetchone()
    if held is not None and held[0] >= lane["max_concurrent_chains"]:
        raise conflict(f"lane {lane_id!r} is full", "lane_full")

    attempt = req.conn.execute(
        "SELECT count(*) FROM sortyard.chain WHERE workspace_id = %s AND task_id = %s",
        [req.workspace_id, task["id"]],
    ).fetchone()
    chain: Doc = {
        "id": f"chain-{task['id']}-{(attempt[0] if attempt else 0) + 1}"[:200],
        "workspace_id": req.workspace_id,
        "task_id": task["id"],
        "workflow": task["workflow"],
        "state": "running",
        "stage_runs": [],
        "revision_round": 0,
        "lane_id": lane_id,
        "started_at": store.now(),
    }
    chain = validate(models.Chain, chain, req.workspace_id)
    store.insert(req.conn, "chain", chain)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "chain",
        chain["id"],
        action="create",
        transition="create",
        before=None,
        after=chain,
    )
    entry = decision_log(req, task, "claim", [], execution_binding_id=binding_id)
    after = {**task, "state": "claimed", "chain_id": chain["id"], "lane_id": lane_id}
    save_task(
        req,
        task,
        after,
        "claim",
        facts={"lane": lane_id, "execution_binding_id": binding_id},
        refs=(f"decision-log:{entry['id']}", f"chain:{chain['id']}"),
    )
    return Reply(201, chain)


@handles("advanceTask")
def advance_task(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"state", "stage"}, {"state"})
    state = body["state"]
    if state not in TASK_STATES + SIDE_STATES:
        raise unprocessable(f"unknown state {state!r}")
    if "stage" in body:
        non_empty_string(body, "stage")
    task = load_task(req, lock=True)
    if state not in ADVANCES.get(task["state"], set()):
        raise conflict(f"no advance from {task['state']} to {state}", "state")
    if state == "in_progress" and "stage" not in body:
        raise unprocessable("in_progress needs the stage")
    after = {**task, "state": state}
    if "stage" in body:
        after["stage"] = body["stage"]
    chain_id = task.get("chain_id")
    if chain_id and "stage" in body:
        chain = store.get(req.conn, "chain", req.workspace_id, chain_id, lock=True)
        if chain is not None and chain.get("state") in ACTIVE_CHAIN:
            store.replace(req.conn, "chain", {**chain, "current_stage": body["stage"]})
    if state == "done":
        set_chain_state(req, chain_id, "succeeded", "succeed")
    save_task(req, task, after, "advance")
    return Reply(200, after)


@handles("handBackTask")
def hand_back_task(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"handback_reason", "handback_evidence"}, {"handback_reason", "handback_evidence"})
    reason = non_empty_string(body, "handback_reason")
    evidence = body["handback_evidence"]
    if (
        not isinstance(evidence, list)
        or not evidence
        or not all(isinstance(e, str) and e for e in evidence)
    ):
        raise unprocessable("handback_evidence must be a non-empty list of non-empty strings")
    task = load_task(req, lock=True)
    if task["state"] not in ("claimed", "in_progress", "in_review", "merging"):
        raise conflict(f"only claimed work is handed back (task is {task['state']})", "state")
    heal: Doc = {
        "id": store.new_id("sh"),
        "workspace_id": req.workspace_id,
        "task_id": task["id"],
        "worker_account": reason,
        "evidence": evidence,
        "assignee": {"kind": "system", "id": "self-heal"},
        "state": "open",
        "opened_at": store.now(),
    }
    heal = validate(models.SelfHeal, heal, req.workspace_id)
    store.insert(req.conn, "self_heal", heal)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "self_heal",
        heal["id"],
        action="create",
        transition="open",
        before=None,
        after=heal,
    )
    set_chain_state(req, task.get("chain_id"), "handed_back", "hand_back")
    entry = decision_log(req, task, "hand_back", [f"handed back: {reason}"])
    after = {
        **task,
        "state": "handed_back",
        "handback_reason": reason,
        "handback_evidence": evidence,
        "self_heal_id": heal["id"],
    }
    save_task(req, task, after, "hand_back", reason=reason, refs=(f"decision-log:{entry['id']}",))
    return Reply(200, after)


@handles("blockTask")
def block_task(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"blocked_reason"}, {"blocked_reason"})
    reason = non_empty_string(body, "blocked_reason")
    task = load_task(req, lock=True)
    if task["state"] in (*TERMINAL, "blocked"):
        raise conflict(f"a {task['state']} task cannot be blocked", "state")
    after = {**task, "state": "blocked", "blocked_reason": reason}
    save_task(req, task, after, "block", reason=reason)
    return Reply(200, after)


@handles("unblockTask")
def unblock_task(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"reason"}, {"reason"})
    reason = non_empty_string(body, "reason")
    task = load_task(req, lock=True)
    if task["state"] != "blocked":
        raise conflict(f"task is {task['state']}, not blocked", "state")
    # Back to the state it was blocked from, as the ledger recorded it.
    previous = store.last_transition_from(req.conn, "task", task["id"], "block") or "todo"
    if previous == "in_progress" and "stage" not in task:
        previous = "claimed"
    after = {k: v for k, v in task.items() if k != "blocked_reason"}
    after["state"] = previous
    save_task(req, task, after, "unblock", reason=reason)
    return Reply(200, after)


@handles("cancelTask")
def cancel_task(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"reason"}, {"reason"})
    reason = non_empty_string(body, "reason")
    task = load_task(req, lock=True)
    if task["state"] in TERMINAL:
        raise conflict(f"task is {task['state']}", "terminal")
    set_chain_state(req, task.get("chain_id"), "cancelled", "cancel")
    after = {**task, "state": "cancelled"}
    save_task(req, task, after, "cancel", reason=reason)
    return Reply(200, after)


@handles("requeueTask")
def requeue_task(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"reason"}, {"reason"})
    reason = non_empty_string(body, "reason")
    task = load_task(req, lock=True)
    if task["state"] not in ("claimed", "blocked", "handed_back"):
        raise conflict(f"a {task['state']} task is not requeued", "state")
    set_chain_state(req, task.get("chain_id"), "cancelled", "requeue")  # releases the slot
    dropped = {"chain_id", "stage", "blocked_reason", "handback_reason", "handback_evidence"}
    after = {k: v for k, v in task.items() if k not in dropped}
    after["state"] = "todo"
    save_task(req, task, after, "requeue", reason=reason)
    return Reply(200, after)


@handles("listTaskDecisionLog")
def list_task_decision_log(req: Request) -> Reply:
    task = load_task(req)
    return listing(req, "decision_log", {"task_id": task["id"]}, order="recorded_at, id")


# --- decisions (§3.3) ---------------------------------------------------------------------


@handles("listDecisions")
def list_decisions(req: Request) -> Reply:
    q = req.query
    filters = {
        "project_id": scoped_project_filter(req.principal, q.get("project_id")),
        "state": q.get("state"),
        "task_id": q.get("task_id"),
    }
    # Newest first by decision time, the time the console shows: open questions (not decided
    # yet) lead, newest asked first; then decided ones, the latest resolved_at first.
    reply = listing(req, "decision", filters, order=DECISION_ORDER)
    with_items(req, reply.body["items"])
    return reply


DECISION_ORDER = "(doc->>'resolved_at')::timestamptz DESC NULLS FIRST, recorded_at DESC, id DESC"


def with_items(req: Request, decisions: list[Doc]) -> None:
    """Each listed decision's subject, resolved on read: ``item_id`` only where its ``task_id``
    names an admitted item of its own project in this workspace, and ``about`` saying what it
    is about either way (that item, a task or chain that is no item, or nothing)."""
    asked = sorted({d["task_id"] for d in decisions if isinstance(d.get("task_id"), str)})
    rows = req.conn.execute(
        "SELECT id, project_id FROM sortyard.item WHERE workspace_id = %s AND id = ANY(%s)",
        [req.workspace_id, asked],
    ).fetchall()
    items = {(r[0], r[1]) for r in rows}
    for d in decisions:
        task, chain = d.get("task_id"), d.get("chain_id")
        if isinstance(task, str) and (task, d.get("project_id")) in items:
            d["item_id"] = task
            d["about"] = task
        elif isinstance(task, str):
            d["about"] = f"Task {task} (no item)"
        elif isinstance(chain, str):
            d["about"] = f"Chain {chain} (no item)"
        else:
            d["about"] = "No item"


def load_decision(req: Request, *, lock: bool = False) -> Doc:
    did = req.params["decision_id"]
    doc = found(store.get(req.conn, "decision", req.workspace_id, did, lock=lock), "decision", did)
    in_project_scope(req.principal, doc.get("project_id"))
    return doc


@handles("getDecision")
def get_decision(req: Request) -> Reply:
    return Reply(200, load_decision(req))


@handles("createDecision")
def create_decision(req: Request) -> Reply:
    doc = validate(models.Decision, req.body, req.workspace_id)
    in_project_scope(req.principal, doc["project_id"])
    # DecisionCreate: created open, with no resolution — no creator can record an answer.
    # item_id and about are served on reads only (listDecisions); a write never carries them.
    refused = {"resolution", "answered_by", "answer_channel", "resolved_at", "item_id", "about"}
    answered = sorted(refused & set(doc))
    if doc["state"] != "open" or answered:
        raise unprocessable("a decision is created open and unanswered", "decision_create")
    if store.exists(req.conn, "decision", req.workspace_id, doc["id"]):
        raise conflict(f"decision {doc['id']!r} exists", "exists")
    store.insert(req.conn, "decision", doc)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "decision",
        doc["id"],
        action="create",
        transition="open",
        before=None,
        after=doc,
    )
    return Reply(201, doc)


@handles("answerDecision")
def answer_decision(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"resolution", "answer_channel"}, {"resolution"})
    resolution = non_empty_string(body, "resolution")
    channel = body.get("answer_channel", "api")
    if channel not in ("ui", "integration_comment", "api"):
        raise unprocessable(f"unknown answer_channel {channel!r}")
    did = req.params["decision_id"]
    before = load_decision(req, lock=True)
    if before["state"] != "open":
        raise conflict(f"decision is {before['state']}", "state")
    if before.get("options") and resolution not in before["options"]:
        raise unprocessable(f"resolution must be one of {before['options']}")
    after = {
        **before,
        "state": "answered",
        "resolution": resolution,
        "answered_by": req.actor,
        "answer_channel": channel,
        "resolved_at": store.now(),
    }
    after = validate(models.Decision, after, req.workspace_id)
    store.replace(req.conn, "decision", after)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "decision",
        did,
        action="update",
        transition="answer",
        before=before,
        after=after,
    )
    return Reply(200, after)


# --- lanes (§3.4) -------------------------------------------------------------------------


@handles("listLanes")
def list_lanes(req: Request) -> Reply:
    scope = req.query.get("scope")
    if scope is not None and scope not in ("conductor", "dispatcher"):
        raise store.bad_request(f"unknown scope {scope!r}")
    return listing(req, "lane", {"scope": scope})


@handles("getLane")
def get_lane(req: Request) -> Reply:
    lid = req.params["lane_id"]
    return Reply(200, found(store.get(req.conn, "lane", req.workspace_id, lid), "lane", lid))


@handles("createLane")
def create_lane(req: Request) -> Reply:
    workspace_wide(req.principal, "a lane")
    doc = validate(models.Lane, req.body, req.workspace_id)
    if store.exists(req.conn, "lane", req.workspace_id, doc["id"]):
        raise conflict(f"lane {doc['id']!r} exists", "exists")
    store.insert(req.conn, "lane", doc)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "lane",
        doc["id"],
        action="create",
        transition="create",
        before=None,
        after=doc,
    )
    return Reply(201, doc)


@handles("updateLane")
def update_lane(req: Request) -> Reply:
    workspace_wide(req.principal, "a lane")
    patch = object_body(req)
    if {"id", "workspace_id"} & set(patch):
        raise conflict("a lane's id and workspace are fixed", "immutable_field")
    lid = req.params["lane_id"]
    before = found(store.get(req.conn, "lane", req.workspace_id, lid, lock=True), "lane", lid)
    after = validate(models.Lane, merge_patch(before, patch), req.workspace_id)
    store.replace(req.conn, "lane", after)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "lane",
        lid,
        action="update",
        transition="update",
        before=before,
        after=after,
    )
    return Reply(200, after)


@handles("deleteLane")
def delete_lane(req: Request) -> Reply:
    workspace_wide(req.principal, "a lane")
    lid = req.params["lane_id"]
    before = found(store.get(req.conn, "lane", req.workspace_id, lid, lock=True), "lane", lid)
    busy = req.conn.execute(
        "SELECT count(*) FROM sortyard.chain WHERE workspace_id = %s AND lane_id = %s"
        " AND state = ANY(%s)",
        [req.workspace_id, lid, list(ACTIVE_CHAIN)],
    ).fetchone()
    if busy is not None and busy[0]:
        raise conflict(f"lane {lid!r} holds {busy[0]} running chain(s)", "lane_busy")
    store.delete(req.conn, "lane", req.workspace_id, lid)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "lane",
        lid,
        action="delete",
        transition="delete",
        before=before,
        after=None,
    )
    return Reply(204)


# --- policies (§3.5, §3.6): definitions, versioned and content-hashed (§5.1) -----------------

DEFINITIONS: dict[str, tuple[str, str, type[models.Model]]] = {
    # operationId suffix -> (table, path parameter, model)
    "Policy": ("policy", "policy_id", models.Policy),
    "PrioritizationPolicy": (
        "prioritization_policy",
        "prioritization_policy_id",
        models.PrioritizationPolicy,
    ),
    "SequencingPolicy": ("sequencing_policy", "sequencing_policy_id", models.SequencingPolicy),
}
PLURAL = {
    "Policy": "Policies",
    "PrioritizationPolicy": "PrioritizationPolicies",
    "SequencingPolicy": "SequencingPolicies",
}


def _definition_handlers(name: str, table: str, param: str) -> None:
    kind = table.replace("_", " ")

    def list_latest(req: Request) -> Reply:
        return listing(req, table, {}, latest_definitions=True)

    def get_latest(req: Request) -> Reply:
        oid = req.params[param]
        return Reply(
            200, found(store.get_definition(req.conn, table, req.workspace_id, oid), kind, oid)
        )

    def list_versions(req: Request) -> Reply:
        oid = req.params[param]
        if store.get_definition(req.conn, table, req.workspace_id, oid) is None:
            raise not_found(kind, oid)
        return listing(req, table, {"id": oid}, order="recorded_at, version")

    def get_version(req: Request) -> Reply:
        oid, version = req.params[param], req.params["version"]
        doc = store.get_definition(req.conn, table, req.workspace_id, oid, version)
        return Reply(200, found(doc, f"{kind} version", f"{oid}@{version}"))

    handles(f"list{PLURAL[name]}")(list_latest)
    handles(f"get{name}")(get_latest)
    handles(f"list{name}Versions")(list_versions)
    handles(f"get{name}Version")(get_version)


for _name, (_table, _param, _model) in DEFINITIONS.items():
    _definition_handlers(_name, _table, _param)


def in_policy_scope(principal: Principal, doc: Doc) -> None:
    """A project-confined operator edits only policies scoped to its own project."""
    if principal.project_id is None:
        return
    if doc.get("scope") != "project":
        workspace_wide(principal, f"a {doc.get('scope')}-scoped policy")
    in_project_scope(principal, doc.get("scope_ref"))


def materialise(req: Request, model: type[models.Model], table: str) -> Doc:
    """A new immutable definition version from the API (DB mode, §5.1): validated, stamped
    with its content hash, recorded."""
    doc = validate(model, req.body, req.workspace_id)
    in_policy_scope(req.principal, doc)
    doc.setdefault("source", "db")
    computed = store.content_hash(doc)
    if doc.get("content_hash", computed) != computed:
        raise unprocessable("content_hash does not match the document", "content_hash")
    doc["content_hash"] = computed
    store.insert(req.conn, table, doc)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        table,
        doc["id"],
        action="create",
        transition="version",
        before=None,
        after=doc,
        facts={"version": doc["version"], "content_hash": computed},
    )
    return doc


@handles("createPolicy")
def create_policy(req: Request) -> Reply:
    body = object_body(req)
    if store.get_definition(req.conn, "policy", req.workspace_id, str(body.get("id"))):
        raise conflict(f"policy {body.get('id')!r} exists; propose a new version", "exists")
    return Reply(201, materialise(req, models.Policy, "policy"))


@handles("proposePolicyVersion")
def propose_policy_version(req: Request) -> Reply:
    body = object_body(req)
    pid = req.params["policy_id"]
    if body.get("id") != pid:
        raise unprocessable("the version's id must be the policy in the path")
    current = found(store.get_definition(req.conn, "policy", req.workspace_id, pid), "policy", pid)
    # Authorize the Policy being versioned, not only the proposed version: a project-confined
    # operator may not take over another project's (or a global) Policy by re-scoping it.
    in_policy_scope(req.principal, current)
    version = body.get("version")
    if isinstance(version, str) and store.get_definition(
        req.conn, "policy", req.workspace_id, pid, version
    ):
        raise conflict(f"policy {pid}@{version} exists; versions are immutable", "exists")
    return Reply(201, materialise(req, models.Policy, "policy"))


# --- the DecisionLog (§3.8) ---------------------------------------------------------------


@handles("listDecisionLog")
def list_decision_log(req: Request) -> Reply:
    q = req.query
    decision = q.get("decision")
    if decision is not None and decision not in ("claim", "skip", "hand_back", "merge", "stall"):
        raise store.bad_request(f"unknown decision {decision!r}")
    filters = {
        "task_id": q.get("task_id"),
        "conductor_pass_id": q.get("conductor_pass_id"),
        "decision": decision,
    }
    extra = project_tasks_clause(req.principal, req.workspace_id)
    return listing(req, "decision_log", filters, order="recorded_at, id", extra=extra)


@handles("getDecisionLogEntry")
def get_decision_log_entry(req: Request) -> Reply:
    did = req.params["decision_log_id"]
    doc = found(
        store.get(req.conn, "decision_log", req.workspace_id, did), "decision log entry", did
    )
    if req.principal.project_id is not None:
        in_project_scope(
            req.principal, task_project(req.conn, req.workspace_id, doc.get("task_id"))
        )
    return Reply(200, doc)


# --- findings (§3.8) ----------------------------------------------------------------------


@handles("createAlert")
def create_alert(req: Request) -> Reply:
    doc = validate(models.Alert, req.body, req.workspace_id)
    source = doc.setdefault("source", req.actor)
    if source != req.actor:
        raise forbidden("a finding is filed under the caller's own identity", "source")
    if req.principal.project_id is not None:
        subject = doc["subject"]
        if subject["kind"] == "project":
            project = subject["ref"]
        elif subject["kind"] == "task":
            project = task_project(req.conn, req.workspace_id, subject["ref"])
        else:
            project = None
        in_project_scope(req.principal, project)
    if doc["state"] != "open":
        raise conflict("a finding is filed open", "initial_state")
    if store.exists(req.conn, "alert", req.workspace_id, doc["id"]):
        raise conflict(f"alert {doc['id']!r} exists", "exists")
    store.insert(req.conn, "alert", doc)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "alert",
        doc["id"],
        action="create",
        transition="open",
        before=None,
        after=doc,
    )
    return Reply(201, doc)


# --- a build worker's two calls (§7) ------------------------------------------------------


def load_stage_run(req: Request, *, lock: bool = False) -> Doc:
    srid = req.params["stage_run_id"]
    if req.principal.role == "build-worker" and req.principal.stage_run_id != srid:
        raise forbidden(
            "a build-worker token reaches only the stage run it was issued for", "stage_run_scope"
        )
    run = found(
        store.get(req.conn, "stage_run", req.workspace_id, srid, lock=lock), "stage run", srid
    )
    if req.principal.project_id is not None:
        in_project_scope(req.principal, stage_run_project(req.conn, req.workspace_id, run))
    return run


@handles("getStageRunContextPacket")
def get_stage_run_context_packet(req: Request) -> Reply:
    run = load_stage_run(req)
    packet: Doc = {"packet_hash": run["inputs_packet_hash"], "items": []}
    if run.get("inputs_packet_ref"):
        packet["packet_ref"] = run["inputs_packet_ref"]
    binding = store.get(
        req.conn, "execution_binding", req.workspace_id, run["execution_binding_id"]
    )
    if binding is not None and isinstance(binding.get("context"), dict):
        packet["recipe"] = binding["context"]["recipe"]
    # Packet content lives in the packet store the Context Assembler fills (Phase 3A); until
    # then the API serves the packet's identity, and says so.
    packet["warnings"] = [
        "packet content is not held by this installation yet: items are served once the "
        "context assembler stores packets; packet_hash identifies the inputs"
    ]
    return Reply(200, packet)


@handles("submitStageRunResult")
def submit_stage_run_result(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"state", "outputs", "observed_facts", "cost", "duration_seconds"}, {"state"})
    if body["state"] not in ("succeeded", "failed"):
        raise unprocessable("a result's state is succeeded or failed")
    before = load_stage_run(req, lock=True)
    if before["state"] not in ("pending", "running"):
        raise conflict(f"the stage run is already {before['state']}: one result per run", "state")
    after = validate(
        models.StageRun, {**before, **body, "finished_at": store.now()}, req.workspace_id
    )
    store.replace(req.conn, "stage_run", after)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "stage_run",
        after["id"],
        action="update",
        transition="result",
        before=before,
        after=after,
    )
    return Reply(200, after)


# --- the Integrator (§3.7a) ---------------------------------------------------------------


@handles("instructIntegrator")
def instruct_integrator(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"task_id", "chain_id"}, {"task_id", "chain_id"})
    task_id = non_empty_string(body, "task_id")
    chain_id = non_empty_string(body, "chain_id")
    iid = req.params["integrator_id"]
    integrator = found(store.get(req.conn, "integrator", req.workspace_id, iid), "integrator", iid)
    task = found(store.get(req.conn, "task", req.workspace_id, task_id, lock=True), "task", task_id)
    chain = found(store.get(req.conn, "chain", req.workspace_id, chain_id), "chain", chain_id)
    if chain.get("task_id") != task_id or task.get("chain_id") != chain_id:
        raise conflict("the chain is not the task's current chain", "chain_mismatch")
    if task["state"] != "merging":
        raise conflict(f"only a merging task is landed (task is {task['state']})", "state")
    # The landing itself happens behind the Integrator's fence (proof receipt, verify approval,
    # tree identity); the instruction is a ledger event the Integrator consumes.
    event = store.append_event(
        req.conn,
        req.workspace_id,
        req.actor,
        "chain",
        chain_id,
        "landing_instructed",
        before=chain.get("state"),
        after=chain.get("state"),
        facts={"integrator_id": iid, "task_id": task_id, "fence": integrator["fence"]},
        refs=[f"integrator:{iid}", f"task:{task_id}"],
    )
    store.audit(
        req.conn,
        req.workspace_id,
        req.actor,
        "create",
        "landing",
        event["id"],
        None,
        {"integrator_id": iid, "task_id": task_id, "chain_id": chain_id},
    )
    return Reply(202, event)


# --- admin: role bindings and service-account tokens (§3.9, §7) ----------------------------


@handles("createRoleBinding")
def create_role_binding(req: Request) -> Reply:
    doc = validate(models.RoleBinding, req.body, req.workspace_id)
    if req.principal.project_id is not None:
        # A project-scoped admin grants within its project only.
        scope = doc["scope"]
        if scope.get("kind") != "project":
            workspace_wide(req.principal, "a workspace-wide role binding")
        in_project_scope(req.principal, scope.get("ref"))
    agent = doc["role"] == "agent-service-account"
    if (doc["principal"]["kind"] == "agent") != agent:
        raise unprocessable(
            "agent-service-account binds an agent principal; the other roles bind operators"
        )
    if store.exists(req.conn, "role_binding", req.workspace_id, doc["id"]):
        raise conflict(f"role binding {doc['id']!r} exists", "exists")
    doc.setdefault("granted_by", req.actor)
    store.insert(req.conn, "role_binding", doc)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "role_binding",
        doc["id"],
        action="create",
        transition="grant",
        before=None,
        after=doc,
    )
    return Reply(201, doc)


@handles("issueServiceAccountToken")
def issue_service_account_token(req: Request) -> Reply:
    issued = auth.issue_service_account_token(
        req.conn,
        req.workspace_id,
        req.params["role_binding_id"],
        object_body(req),
        req.actor,
        req.token_ttl_seconds,
        issuer_project_id=req.principal.project_id,
    )
    return Reply(201, issued.body())


@handles("issueOperatorToken")
def issue_operator_token(req: Request) -> Reply:
    """A break-glass operator token for an operator-role binding, under the CLI's rules
    (`auth.issue_operator_token_by_api`); its value is in this response only."""
    body = auth.issue_operator_token_by_api(
        req.conn,
        req.workspace_id,
        req.params["role_binding_id"],
        object_body(req),
        req.actor,
        req.token_ttl_seconds,
        issuer_project_id=req.principal.project_id,
    )
    return Reply(201, body)


# --- the kernel's tracker view (HARNESS-V3 §3.2) --------------------------------------------
#
# The item workflow owns item state and sortyard.kernel.ledger records it. These operations
# read that projection (the queue, every item, one item, its timeline). The one that is not a
# read sends the workflow a request and writes nothing: no operation here, or anywhere in
# this module, changes an item's state. Admission creates an item with no state
# (sortyard.kernel.admission) and starts its workflow.


@handles("getProjectQueue")
def get_project_queue(req: Request) -> Reply:
    project_id = req.params["project_id"]
    in_project_scope(req.principal, project_id)
    return Reply(200, {"items": ledger.queue(req.conn, req.workspace_id, project_id)})


@handles("listProjectAsks")
def list_project_asks(req: Request) -> Reply:
    """A project's open asks, ranked by how many items wait on each (SY-DEC-040, P4)."""
    project_id = req.params["project_id"]
    in_project_scope(req.principal, project_id)
    found = asks.open_asks(req.conn, req.workspace_id, project_id)
    # An ask with a cause of its own (a withdrawn blocker) asks no question of the item's table:
    # it is answered by relinking the item (amendItem, or a replacement) or withdrawing it.
    # An item withdrawn with its fix rounds spent takes one answer: a new item with its spec.
    questions = ask_questions(req, [ask["item_id"] for ask in found if ask["cause"] is None])

    def own(cause: str | None) -> Doc:
        spent = cause == FIX_ROUNDS_SPENT
        return {"stop_cause": cause, "answers": [policies.START_OVER] if spent else []}

    return Reply(
        200,
        {
            "asks": [
                {
                    **ask,
                    **questions.get(ask["item_id"], own(ask["cause"])),
                }
                for ask in found
            ]
        },
    )


#: The pickup preview's reason codes, one per queued item (getPickupPreview).
ELIGIBLE, HELD_DEPENDENCY, HELD_ENDED_BLOCKER, LANE_FULL, LANE_NOT_RUN = (
    "eligible",
    "held-dependency",
    "held-ended-blocker",
    "lane-full",
    "lane-not-run",
)
#: How many next claims the pickup preview gives by default, and at most.
PREVIEW_CLAIMS, PREVIEW_CLAIMS_MAX = 10, 50

# A project's queued items that hold no grant: the items the scheduler reads as queued, an
# admitted item with no state yet within its window included. Shown in the project queue's
# order (`sortyard.kernel.ledger.queue`, link order).
_PREVIEW_QUEUE = (
    "SELECT i.id, i.title, s.lane, i.state FROM sortyard.item AS i"
    " JOIN sortyard.item_spec AS s ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
    " WHERE i.workspace_id = %(ws)s AND i.project_id = %(project)s"
    "   AND (%(lane)s::text IS NULL OR s.lane = %(lane)s)"
    "   AND (i.state_kind = 'queue' OR i.state IS NULL AND i.created_at > %(at)s - %(window)s)"
    "   AND NOT EXISTS (SELECT 1 FROM sortyard.item_slot AS g"
    "                   WHERE (g.workspace_id, g.item_id) = (i.workspace_id, i.id)"
    "                     AND (g.release_at IS NULL OR g.release_at > %(at)s))"
    " ORDER BY i.position"
)

# A project's items holding a slot that have not ended (an ended item's slot is free).
_PREVIEW_SLOTS = (
    "SELECT i.id, i.title, g.lane, i.state, i.state_kind, g.granted_at"
    " FROM sortyard.item_slot AS g JOIN sortyard.item AS i"
    "   ON (i.workspace_id, i.id) = (g.workspace_id, g.item_id)"
    " WHERE g.workspace_id = %(ws)s AND i.project_id = %(project)s"
    "   AND (%(lane)s::text IS NULL OR g.lane = %(lane)s)"
    "   AND i.state_kind IS DISTINCT FROM 'terminal'"
    "   AND (g.release_at IS NULL OR g.release_at > %(at)s)"  # a window ended: free
    " ORDER BY g.granted_at, i.position"
)


def _preview_blockers(
    conn: Conn, workspace_id: str, items: list[str]
) -> dict[str, list[tuple[str, bool, bool]]]:
    """By item: its blockers that are not merged, each (id, ended, in the item's project)."""
    if not items:
        return {}
    rows = conn.execute(
        "SELECT l.item_id, l.blocked_by, b.state_kind = 'terminal' AS ended,"
        "       b.project_id = i.project_id AS here"
        " FROM sortyard.item_link AS l"
        " JOIN sortyard.item AS i ON (i.workspace_id, i.id) = (l.workspace_id, l.item_id)"
        " JOIN sortyard.item AS b ON (b.workspace_id, b.id) = (l.workspace_id, l.blocked_by)"
        " LEFT JOIN sortyard.item_spec AS bs"
        "   ON (bs.workspace_id, bs.item_id) = (b.workspace_id, b.id)"
        " WHERE l.workspace_id = %s AND l.item_id = ANY(%s)"
        f"  AND NOT COALESCE(b.state = ANY({merged_of('bs', pins_ready(conn))}), false)"
        " ORDER BY l.item_id, l.blocked_by",
        (workspace_id, items, states.merged_states()),
    ).fetchall()
    found: dict[str, list[tuple[str, bool, bool]]] = {}
    for item, blocker, ended, here in rows:
        found.setdefault(item, []).append((blocker, bool(ended), bool(here)))
    return found


@contextmanager
def _snapshot(req: Request) -> Iterator[Conn]:
    """A read-only connection whose reads all see one snapshot of the database (REPEATABLE
    READ): the request's own transaction is READ COMMITTED and already begun, so a grant
    committed between two of its reads would show an item both queued and holding a slot."""
    if req.connect is None:
        raise ApiError(503, "Service Unavailable", "database unavailable", "database")
    with req.connect() as conn:
        before = conn.isolation_level, conn.read_only
        conn.isolation_level, conn.read_only = IsolationLevel.REPEATABLE_READ, True
        try:
            with conn.transaction():
                yield conn
        finally:
            conn.isolation_level, conn.read_only = before


def _preview_query(req: Request) -> tuple[str, str | None, int]:
    """getPickupPreview's parameters (project, lane or None, claims), or 400: an empty value
    is malformed, never taken for an omitted one."""
    for name in ("project_id", "lane_id", "claims"):
        if name in req.blank:
            raise store.bad_request(f"{name} may not be empty")
    project_id = req.query.get("project_id")
    if project_id is None:
        raise store.bad_request("project_id is required")
    if not store.is_id(project_id):
        raise store.bad_request("project_id is not an identifier")
    raw = req.query.get("claims", str(PREVIEW_CLAIMS))
    if not re.fullmatch(r"[0-9]{1,3}", raw) or not 1 <= int(raw) <= PREVIEW_CLAIMS_MAX:
        raise store.bad_request(f"claims is an integer from 1 to {PREVIEW_CLAIMS_MAX}")
    return project_id, req.query.get("lane_id"), int(raw)


@handles("getPickupPreview")
def get_pickup_preview(req: Request) -> Reply:
    """What the scheduler will grant next in a project, and why each queued item waits (I96,
    DESIGN section 6 view 2). A read of the kernel's own records (the queue, the slot grants and
    the lanes this deployment runs), all from one snapshot, through the scheduler's own order
    (`sortyard.kernel.scheduler.ranking` per lane, `grant_order` across lanes for the open
    stays the scheduler owns, as the observer's passes ask: an item with no open stay yet keeps
    its place in its lane's ranking but asks nothing); it writes nothing. Another project's
    items are never shown: a blocker there is counted in its item's reason, not named, and its
    items holding or taking a lane's slots count in that lane's free slots only (a lane's
    `held` counts this project's holders alone)."""
    project_id, lane_id, claims = _preview_query(req)
    in_project_scope(req.principal, project_id)
    lanes: Mapping[str, Lane] = req.kernel.lanes if req.kernel is not None else {}
    if lane_id is not None and lane_id not in lanes:
        raise not_found("lane", lane_id)
    window = scheduler.FIRST_RECORD_WINDOW
    merged = states.merged_states()
    with _snapshot(req) as conn:
        with conn.cursor(row_factory=dict_row) as cursor:
            # One time for every expiry the preview reads (a grant's window, an admitted item's
            # first-record window), its own reads and the scheduler's alike, and the time it says
            # it computed at: a window ending between two reads would otherwise show a grant
            # both held and free in one reply.
            computed_at = scheduler.cutoff(conn)
            values = {
                "ws": req.workspace_id,
                "project": project_id,
                "lane": lane_id,
                "window": window,
                "at": computed_at,
            }
            queued = cursor.execute(_PREVIEW_QUEUE, values).fetchall()
            holders = cursor.execute(_PREVIEW_SLOTS, values).fetchall()
        # Who asks the scheduler: the observer's passes ask for every open stay the scheduler
        # owns, oldest first. An item admitted moments ago whose workflow has not yet recorded
        # a state keeps its place in its lane's ranking, but asks nothing until it records its
        # open stay, so nothing is granted to it before then. Ids alone are read (R7).
        stays = open_stay_keys(conn, scheduler.SCHEDULER_OWNER)
        # The project queue's own order (link order: a blocker before what it blocks).
        place = {
            row["id"]: n for n, row in enumerate(ledger.queue(conn, req.workspace_id, project_id))
        }
        queued.sort(key=lambda row: place.get(row["id"], len(place)))
        lane_names: set[str] = {str(row["lane"]) for row in [*queued, *holders]}
        if lane_id is not None:
            lane_names.add(lane_id)
        shown = sorted(lane_names & set(lanes))
        free: dict[str, int] = {}
        ranked: dict[str, list[scheduler.Key]] = {}
        for name in shown:
            free[name] = scheduler.free_slots(conn, lanes[name], computed_at)
            ranked[name] = [
                (tenant, item)
                for tenant, item, _, _ in scheduler.ranking(conn, lanes[name], merged, computed_at)
            ]
        blockers = _preview_blockers(conn, req.workspace_id, [row["id"] for row in queued])
    # The order the observer's passes get slots granted, every lane shown together: they ask
    # for the open stays (`stays`), and the scheduler grants from each lane's ranking.
    order = scheduler.grant_order(ranked, stays)
    queue: list[Doc] = []
    for position, row in enumerate(queued):
        waits = blockers.get(row["id"], [])
        ended = [b for b in waits if b[1]]
        if ended:
            reason, named = HELD_ENDED_BLOCKER, ended
        elif waits:
            reason, named = HELD_DEPENDENCY, waits
        elif row["lane"] not in lanes:
            reason, named = LANE_NOT_RUN, []
        elif free[row["lane"]] > 0:
            reason, named = ELIGIBLE, []
        else:
            reason, named = LANE_FULL, []  # every slot of its lane is held
        queue.append(
            {
                "item_id": row["id"],
                "title": row["title"],
                "lane": row["lane"],
                "state": row["state"],
                "position": position,
                "reason": reason,
                "blockers": [b[0] for b in named if b[2]],
            }
        )
    eligible = {doc["item_id"]: doc["lane"] for doc in queue if doc["reason"] == ELIGIBLE}
    next_claims = [
        {"item_id": item, "lane": eligible[item]}
        for tenant, item in order
        if tenant == req.workspace_id and item in eligible
    ]
    return Reply(
        200,
        {
            "project_id": project_id,
            "lane_id": lane_id,
            "computed_at": computed_at.isoformat(),
            "lanes": [
                {
                    "lane": name,
                    "slots": lanes[name].slots,
                    "free": free[name],
                    "held": sum(1 for row in holders if row["lane"] == name),
                }
                for name in shown
            ],
            "queue": queue,
            "slots": [
                {
                    "item_id": row["id"],
                    "title": row["title"],
                    "lane": row["lane"],
                    "state": row["state"],
                    "state_kind": row["state_kind"],
                    "granted_at": row["granted_at"].isoformat(),
                }
                for row in holders
            ],
            "next_claims": next_claims[:claims],
        },
    )


def ask_questions(req: Request, item_ids: Sequence[str]) -> dict[str, Doc]:
    """By item: the cause of the question it asks a person and the answers that fit it (D3,
    as getItem's `question`), or a null cause and no answers where its table lists none or no
    question is open (an ended item whose cleanup was refused)."""
    held: dict[str, Doc] = {
        item: {"cause": None, "stop_cause": None, "answers": []} for item in item_ids
    }
    if not item_ids or not pins_ready(req.conn):
        return held
    rows = req.conn.execute(
        "SELECT i.id, r.detail, p.table_record, s.spec FROM sortyard.item AS i"
        " JOIN sortyard.item_pin AS p ON (p.workspace_id, p.item_id) = (i.workspace_id, i.id)"
        " LEFT JOIN sortyard.item_spec AS s"
        "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
        " LEFT JOIN sortyard.item_run AS r"
        "   ON (r.workspace_id, r.item_id, r.sequence) = (i.workspace_id, i.id, i.sequence)"
        " WHERE i.workspace_id = %s AND i.id = ANY(%s)",
        (req.workspace_id, list(item_ids)),
    ).fetchall()
    for item, detail, table, spec in rows:
        asked = open_question(detail)
        if asked is None:
            continue
        question = question_answers(table, detail, spec)
        if question is not None:
            held[item] = {**question, "stop_cause": stop_cause(asked)}
    return held


def stop_cause(question: Doc) -> str | None:
    """Why the item stopped, as its question recorded it. The answers are looked up by a coarser
    cause (`policies.cause_of`: a stop the table lists no answers for takes a limit's), which
    would say of an output that could not be read that the item ran out of time."""
    looked_up = policies.cause_of(question)
    recorded = _word(question.get("cause"))
    if looked_up == "limit" and recorded not in (None, "outcome"):
        return recorded
    return looked_up


#: The kinds of state an item can be in (sortyard.kernel.states.State.kind).
STATE_KINDS = ("queue", "work", "need", "decision", "terminal")

_ITEMS = (
    "SELECT i.id, i.title, i.milestone_id, s.lane, s.repository, i.state, i.state_kind,"
    "       i.owner, i.entered_at"
    " FROM sortyard.item AS i"
    " LEFT JOIN sortyard.item_spec AS s ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
    " WHERE i.workspace_id = %s AND i.project_id = %s"
    "   AND (%s::text IS NULL OR COALESCE(i.state_kind, 'queue') = %s::text)"
    " ORDER BY i.position LIMIT %s OFFSET %s"
)


@handles("listItems")
def list_items(req: Request) -> Reply:
    """Every item of a project, ended ones included, in creation order and a page at a time:
    the read that finds a withdrawn item, which the queue no longer lists. An item not started
    yet is of the kind `queue`, as listItemProjects counts it."""
    project_id = req.params["project_id"]
    in_project_scope(req.principal, project_id)
    kind = req.query.get("state_kind")
    if kind is not None and kind not in STATE_KINDS:
        raise store.bad_request(f"unknown state_kind {kind!r}")
    paging = store.Page.parse(req.query)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            _ITEMS,
            (req.workspace_id, project_id, kind, kind, paging.limit + 1, paging.offset),
        ).fetchall()
    items = [
        {**row, "entered_at": row["entered_at"].isoformat() if row["entered_at"] else None}
        for row in rows[: paging.limit]
    ]
    return Reply(
        200,
        {"items": items, "next_cursor": paging.cursor_after(len(items), len(rows) > paging.limit)},
    )


_ITEM_PROJECTS = (
    "SELECT project_id, COALESCE(state_kind, 'queue') AS kind, count(*) AS n"
    " FROM sortyard.item WHERE workspace_id = %s"
    "  AND (%s::text IS NULL OR project_id = %s::text)"
    " GROUP BY project_id, COALESCE(state_kind, 'queue') ORDER BY project_id"
)


@handles("listItemProjects")
def list_item_projects(req: Request) -> Reply:
    """The projects that have items, each with its items counted by state kind (an item not
    yet started counts as queued) and its open asks, as listProjectAsks lists them: what a
    console offers as a project picker, and which projects its Inbox reads. A project-confined
    token sees only its own project."""
    only = req.principal.project_id
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(_ITEM_PROJECTS, (req.workspace_id, only, only)).fetchall()
    projects: dict[str, dict[str, int]] = {}
    for row in rows:
        counts = projects.setdefault(row["project_id"], dict.fromkeys(STATE_KINDS, 0))
        if row["kind"] in counts:
            counts[row["kind"]] += row["n"]
    waiting = asks.count_open(req.conn, req.workspace_id, list(projects))
    return Reply(
        200,
        {
            "items": [
                {"project_id": p, "counts": c, "asks": waiting[p]}
                for p, c in sorted(projects.items())
            ]
        },
    )


# --- item throughput (owner intent I96): computed on each call, never stored ---------------
#
# One project's item_run rows, read whole on every call: per UTC day of the window the items
# merged and withdrawn and the escalations entered, with the hours from admission to merge of
# that day's merges; the hours spent per state over the window; and, now, the oldest open item
# of each state kind. Nothing here is cached or written.

#: An escalation is a stay entered in a state a person owns (the shipped table's escalated).
ESCALATION_OWNER = PERSON_OWNER

# The whole response is read by one statement, so by one snapshot of the ledger, and everything
# in it is cut off at one instant, `now` (the response's computed_at): a stay entered after it is
# not counted, and a stay left after it is still open. A merge is a stay entered in one of the
# item's merged states (its pinned table's when items pin them, else the image's, as the
# scheduler and the asks read them); a withdrawal is any other terminal stay (an item that ends
# without merging, whatever its table names that state). Elapsed time is taken between
# timestamptz values in SQL, so it never depends on the session's time zone.
_THROUGHPUT = (
    "WITH r AS ("
    "  SELECT r.*, {merged} AS merged_states"
    "  FROM sortyard.item_run AS r"
    "  JOIN sortyard.item AS i ON (i.workspace_id, i.id) = (r.workspace_id, r.item_id)"
    "  {spec_join}"
    "  WHERE r.workspace_id = %(ws)s AND i.project_id = %(project)s"
    "    AND r.entered_at <= %(now)s"
    ")"
    " SELECT 'entry' AS part, r.item_id, r.state, r.state_kind, r.entered_at AS at,"
    "   r.state = ANY(r.merged_states) AS merged, r.owner = %(person)s AS escalation,"
    "   extract(epoch FROM r.entered_at - coalesce(f.entered_at, r.entered_at))::float8 AS seconds"
    " FROM r LEFT JOIN sortyard.item_run AS f"
    "   ON (f.workspace_id, f.item_id, f.sequence) = (r.workspace_id, r.item_id, 1)"
    " WHERE r.entered_at >= %(start)s"
    "   AND (r.state_kind = 'terminal' OR r.state = ANY(r.merged_states) OR r.owner = %(person)s)"
    " UNION ALL"
    " SELECT 'stay', NULL, r.state, NULL, NULL, NULL, NULL, sum(extract(epoch FROM"
    "   least(coalesce(r.left_at, %(now)s), %(now)s) - greatest(r.entered_at, %(start)s)"
    " ))::float8"
    " FROM r WHERE r.state_kind <> 'terminal' AND coalesce(r.left_at, %(now)s) > %(start)s"
    " GROUP BY r.state"
    " UNION ALL"
    " SELECT * FROM (SELECT DISTINCT ON (r.state_kind) 'oldest', r.item_id, r.state,"
    "   r.state_kind, r.entered_at, NULL::boolean, NULL::boolean,"
    "   extract(epoch FROM %(now)s - r.entered_at)::float8"
    "   FROM r WHERE r.state_kind <> 'terminal' AND (r.left_at IS NULL OR r.left_at > %(now)s)"
    "   ORDER BY r.state_kind, r.entered_at, r.item_id) AS o"
)


def _throughput_query(pinned: bool) -> str:
    """The throughput statement; the merged states are the item's pinned ones when items pin
    them, else the image's."""
    if pinned:
        return _THROUGHPUT.format(
            merged="COALESCE(s.merged_states, %(merged)s)",
            spec_join="LEFT JOIN sortyard.item_spec AS s"
            " ON (s.workspace_id, s.item_id) = (r.workspace_id, r.item_id)",
        )
    return _THROUGHPUT.format(merged="%(merged)s::text[]", spec_join="")


def _hours(seconds: float) -> float:
    return round(seconds / 3600, 4)


def nearest_rank(values: Sequence[float], percent: int) -> float:
    """The nearest-rank percentile: the smallest value with at least `percent`% of the values
    at or below it (rank ceil(percent/100 * n), from 1)."""
    ordered = sorted(values)
    rank = max(1, -(-percent * len(ordered) // 100))
    return ordered[rank - 1]


def median(values: Sequence[float]) -> float:
    """The middle value; with an even count, the mean of the two middle values."""
    ordered, half = sorted(values), len(values) // 2
    return ordered[half] if len(ordered) % 2 else (ordered[half - 1] + ordered[half]) / 2


@handles("getItemThroughput")
def get_item_throughput(req: Request) -> Reply:
    """How a project's items moved over the last `days` UTC days (today included), computed
    from its sortyard.item_run rows on this call."""
    project_id = req.query.get("project_id")
    if not project_id:
        raise store.bad_request("project_id is required")
    in_project_scope(req.principal, project_id)
    raw = req.query.get("days", "7")
    if not WHOLE.fullmatch(raw) or not 1 <= int(raw) <= 90:
        raise store.bad_request("days is a whole number from 1 to 90")
    days = int(raw)
    (now,) = req.conn.execute("SELECT now()").fetchone()  # type: ignore[misc]
    now = now.astimezone(UTC)
    first = now.date() - timedelta(days=days - 1)
    start = datetime(first.year, first.month, first.day, tzinfo=UTC)
    args = {
        "ws": req.workspace_id,
        "project": project_id,
        "start": start,
        "now": now,
        "merged": merged_states(),
        "person": ESCALATION_OWNER,
    }
    dates = [first + timedelta(days=n) for n in range(days)]
    counts = {d: {"merged": 0, "withdrawn": 0, "escalations": 0} for d in dates}
    to_merge: dict[Any, list[float]] = {d: [] for d in dates}
    state_hours: dict[str, float] = {}
    oldest: dict[str, dict[str, Any]] = {}
    ended: dict[str, bool] = {}  # by item: whether it is one of the window's merges
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(_throughput_query(pins_ready(req.conn)), args).fetchall()
    for row in rows:
        if row["part"] == "stay":
            state_hours[row["state"]] = _hours(row["seconds"])
        elif row["part"] == "oldest":
            oldest[row["state_kind"]] = {
                "item_id": row["item_id"],
                "state": row["state"],
                "entered_at": row["at"].astimezone(UTC).isoformat(),
                "age_seconds": int(row["seconds"]),
            }
        else:
            day = row["at"].astimezone(UTC).date()
            if row["merged"] or row["state_kind"] == "terminal":
                ended[row["item_id"]] = ended.get(row["item_id"], False) or row["merged"]
            if row["merged"]:
                counts[day]["merged"] += 1
                to_merge[day].append(row["seconds"] / 3600)
            elif row["state_kind"] == "terminal":
                counts[day]["withdrawn"] += 1
            if row["escalation"]:
                counts[day]["escalations"] += 1
    daily = [
        {
            "date": d.isoformat(),
            **counts[d],
            "merge_hours_median": round(median(to_merge[d]), 4) if to_merge[d] else None,
            "merge_hours_p90": round(nearest_rank(to_merge[d], 90), 4) if to_merge[d] else None,
        }
        for d in dates
    ]
    # The window's figures are over every merge in it, never a combination of daily ones.
    merges = [hours for d in dates for hours in to_merge[d]]
    window = {
        "merged": len(merges),
        "merge_hours_median": round(median(merges), 4) if merges else None,
        "merge_hours_p90": round(nearest_rank(merges, 90), 4) if merges else None,
    }
    return Reply(
        200,
        {
            "project_id": project_id,
            "days": days,
            "window_start": start.isoformat(),
            "computed_at": now.isoformat(),
            "window": window,
            "daily": daily,
            "ended": [{"item_id": i, "merged": merged} for i, merged in sorted(ended.items())],
            "hours_by_state": dict(sorted(state_hours.items())),
            "oldest_open": dict(sorted(oldest.items())),
        },
    )


# --- lane rate (I119): merges per busy lane-hour, computed on each call, never stored -------
#
# Per lane, over [since, until): the items of the lane (its item_spec.lane) that entered one of
# their merged states in the window, those that entered any other terminal state in it, and the
# busy lane-hours: the sum over the lane's items of each non-terminal stay's time inside the
# window (a slot is held by an item until it ends, so two items open at once count both slots'
# time; a stay still open at `until` counts up to `until`). One statement, one snapshot.
_LANE_RATE = (
    "WITH r AS ("
    "  SELECT r.item_id, r.state, r.state_kind, r.entered_at, r.left_at, s.lane,"
    "    {merged} AS merged_states"
    "  FROM sortyard.item_run AS r"
    "  JOIN sortyard.item_spec AS s ON (s.workspace_id, s.item_id) = (r.workspace_id, r.item_id)"
    "  WHERE r.workspace_id = %(ws)s AND r.entered_at < %(until)s"
    ")"
    " SELECT lane,"
    "   count(DISTINCT item_id) FILTER (WHERE entered_at >= %(since)s"
    "     AND state = ANY(merged_states)) AS merged,"
    "   count(DISTINCT item_id) FILTER (WHERE entered_at >= %(since)s"
    "     AND state_kind = 'terminal' AND NOT state = ANY(merged_states)) AS ended,"
    "   coalesce(sum(extract(epoch FROM"
    "     least(coalesce(left_at, %(until)s), %(until)s) - greatest(entered_at, %(since)s)"
    "   )) FILTER (WHERE state_kind <> 'terminal' AND NOT state = ANY(merged_states)"
    "     AND coalesce(left_at, %(until)s) > %(since)s), 0)::float8 AS seconds"
    " FROM r GROUP BY lane"
)


def _lane_rate_instant(req: Request, name: str) -> datetime:
    raw = req.query.get(name)
    if raw is None:
        raise store.bad_request(f"{name} is required")
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        raise store.bad_request(f"{name} is an ISO 8601 date-time with an offset") from None
    if at.tzinfo is None:
        raise store.bad_request(f"{name} is an ISO 8601 date-time with an offset")
    try:
        # An offset can carry an instant past the range a UTC datetime holds (year 1 to 9999).
        return at.astimezone(UTC)
    except OverflowError:
        raise store.bad_request(f"{name} is outside the supported UTC range") from None


@handles("getLaneRate")
def get_lane_rate(req: Request) -> Reply:
    """Per lane over [since, until): items merged, items ended otherwise, busy lane-hours, and
    merges per busy lane-hour, computed from sortyard.item_run on this call."""
    workspace_wide(req.principal, "a lane's rate")
    since, until = _lane_rate_instant(req, "since"), _lane_rate_instant(req, "until")
    if until <= since:
        raise store.bad_request("until is after since")
    merged = (
        "COALESCE(s.merged_states, %(merged)s)" if pins_ready(req.conn) else "%(merged)s::text[]"
    )
    args = {"ws": req.workspace_id, "since": since, "until": until, "merged": merged_states()}
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(_LANE_RATE.format(merged=merged), args).fetchall()
    found_rows = {row["lane"]: row for row in rows}
    names = set(found_rows)
    if req.kernel is not None:
        names |= set(req.kernel.lanes)
    names |= {
        lane
        for (lane,) in req.conn.execute(
            "SELECT DISTINCT lane FROM sortyard.item_spec WHERE workspace_id = %s",
            (req.workspace_id,),
        ).fetchall()
    }
    lanes = []
    for name in sorted(names):
        row = found_rows.get(name)
        merges = int(row["merged"]) if row else 0
        # Both fields come from the elapsed seconds at full precision: nothing is rounded
        # before it is divided, and a short busy time is not rounded away to zero.
        seconds = float(row["seconds"]) if row else 0.0
        lanes.append(
            {
                "lane": name,
                "merged": merges,
                "ended_otherwise": int(row["ended"]) if row else 0,
                "busy_hours": seconds / 3600,
                "merges_per_busy_hour": merges * 3600 / seconds if seconds > 0 else 0.0,
            }
        )
    return Reply(200, {"since": since.isoformat(), "until": until.isoformat(), "lanes": lanes})


# --- hand actions per merged item (FIX-CHECKLIST class 6) ---------------------------------
#
# The exit report's own count (sortyard.report.exit_report.hand_actions), served: one
# definition of a hand, so this and sortyard-exit-report never disagree.


def _instant(req: Request, name: str, default: datetime | None = None) -> datetime:
    """A window bound of the query, read by the exit report's own parser (`cutoff`): given
    (even empty) it must be a date-time with its offset; absent, `default` or required."""
    if name not in req.query:
        if default is not None:
            return default
        raise store.bad_request(f"{name} is required (an ISO 8601 time with its offset)")
    try:
        return cutoff(req.query[name])
    except ValueError:
        raise store.bad_request(f"{name} is an ISO 8601 time with its offset") from None


@handles("getProjectHandActions")
def get_project_hand_actions(req: Request) -> Reply:
    """Per item of the project that ended in [since, until), its end state and its hands
    (each with its time and kind), and the totals: merged items, hands, hands per merged item."""
    project_id = req.params["project_id"]
    in_project_scope(req.principal, project_id)
    since = _instant(req, "since")
    until = _instant(req, "until", datetime.now(UTC))
    if until <= since:
        raise store.bad_request("until is after since")
    return Reply(200, hand_actions(req.conn, req.workspace_id, project_id, since, until))


def load_item(req: Request) -> str:
    """The item this request names, checked to exist in the workspace and the caller's scope."""
    item_id = req.params["item_id"]
    row = req.conn.execute(
        "SELECT project_id FROM sortyard.item WHERE workspace_id = %s AND id = %s",
        (req.workspace_id, item_id),
    ).fetchone()
    if row is None:
        raise not_found("item", item_id)
    in_project_scope(req.principal, row[0])
    return item_id


@handles("getItemTimeline")
def get_item_timeline(req: Request) -> Reply:
    item_id = load_item(req)
    pinned = (
        req.conn.execute(
            "SELECT definitions FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
            (req.workspace_id, item_id),
        ).fetchone()
        if pins_ready(req.conn)
        else None
    )
    return Reply(
        200,
        {
            "items": [
                _served(e) for e in ledger.timeline(req.conn, req.workspace_id, item_id) or []
            ],
            "definitions": pinned[0] if pinned is not None else None,
        },
    )


#: A whole-number query parameter: ASCII decimal digits, at most nine.
WHOLE = re.compile(r"[0-9]{1,9}")


def _whole(req: Request, name: str, low: int) -> int | None:
    """The query parameter `name` as a whole number of at least `low`; None when absent."""
    raw = req.query.get(name)
    if raw is None:
        return None
    if not WHOLE.fullmatch(raw) or int(raw) < low:
        raise store.bad_request(f"{name} is a whole number from {low}, in decimal digits")
    return int(raw)


def log_path(workspace: str, item: str, dispatch: int) -> str:
    """Where getItemLog serves the log of one dispatch of an item."""
    ws, it = urllib.parse.quote(workspace, safe=""), urllib.parse.quote(item, safe="")
    return f"/v1/workspaces/{ws}/items/{it}/log?dispatch={dispatch}"


#: The owners whose Jobs' output is withheld as a reviewer's text (R7): those that review, and
#: those a review's reason goes back to in their brief for a revision (the designer, the author),
#: whose agents can repeat it in any words of their output.
REVIEW_TEXT_OWNERS = frozenset(
    {
        states.REVIEWER_OWNER,
        admission.DESIGN_REVIEWER_OWNER,
        states.DELIVERY_REVIEWER_OWNER,
        admission.DESIGNER_OWNER,
        states.AUTHOR_OWNER,
    }
)
#: The container of a worker Job that runs before its agent, and the line its push container
#: prints a review's whole result on (sortyard.lane.worker.CLONE, FULL_MARKER).
CLONE = "clone"
FULL_MARKER = "sortyard-worker: full result "
#: What stands in a served log for a line that holds what a reviewer wrote.
REVIEW_WITHHELD = "[withheld: what a review wrote is read with the item's findings]"
#: The fixed texts Sortyard itself writes on a dispatch's log (container `LOG_SELF`): a closed list,
#: compared whole. Any other such line of a review's log may carry the reviewer's words (a design
#: review's revise reason does), so `REVIEW_ASKED` is served for it until its text is listed here.
SELF_TEXTS = frozenset({LOG_TRUNCATED})
REVIEW_ASKED = "The review asked for a change. Its findings are listed above."
#: What is served of a line such a Job's agent or push container printed: the notices of the agent
#: command (worker/agent.py) and of the worker's entry point, in their own fixed words and numbers.
#: The agent runs commands there and Codex's words are put into notices, so a prefix says
#: nothing of who wrote the rest: whatever follows what matches here is withheld.
_NOTICE = re.compile(
    r"estate-agent: progress \+[0-9]{1,6}s turn [0-9]{1,6}"
    r"|estate-agent: (?:review|design-review|delivery-review|design|draft) failed:"
    r"(?: Codex refused the review:"
    r"| Codex exited -?[0-9]{1,3} with no result:"
    r"| Codex failed \(exit -?[0-9]{1,3}\):"
    r"| Codex ran past the time limit of [0-9.e+]{1,12} s and was stopped"
    r"| stopped by signal [0-9]{1,2}"
    r"| the model account is out of capacity:"
    r"| the reviewer changed the repository; its answer is not used"
    r"| the review answer does not end with a JSON object)?"
    r"|the agent command ran past its limit: stopped"
    r"|the agent command could not be run:"
    r"|the agent's entry point ended without a result"
)
#: A result record that names findings (a review's, or a fix's answers by their keys), in any Job.
#: Read by its shape, not parsed: masking or a cut can leave it no JSON.
_REVIEW_RECORD = re.compile(
    r"\s*\{.*\"(?:verdict|findings|new|noticed|recorded|outside|answers|disposition"
    r"|design-review|delivery-review)\"\s*:"
)


def _log_text(container: str, text: str, review: bool) -> str:
    """One kept log entry as served (R7): each line of it a reviewer wrote, or that carries a
    review's result, is `REVIEW_WITHHELD`. The entry itself stays as stored, for the kernel to
    recover a result from (R9). With `review` (`_review_text`) only the fixed words of known
    notices are shown (`_NOTICE`), and of the kernel's own lines only its fixed texts
    (`SELF_TEXTS`); the clone before the agent holds no reviewer's text."""
    if container == LOG_SELF:
        return text if not review or text in SELF_TEXTS else REVIEW_ASKED
    if container == CLONE:
        return text
    shown: list[str] = []
    for line in text.split("\n"):
        if review:
            notice = _NOTICE.match(line)
            if notice is not None:
                whole = notice.end() == len(line)
                shown.append(line if whole else f"{notice[0]} {REVIEW_WITHHELD}")
                continue
        elif not line.startswith(FULL_MARKER) and _REVIEW_RECORD.match(line) is None:
            shown.append(line)
            continue
        if not shown or shown[-1] != REVIEW_WITHHELD:
            shown.append(REVIEW_WITHHELD)
    return "\n".join(shown)


def _review_text(req: Request, item_id: str, dispatch: int) -> bool:
    """Whether a dispatch's Jobs write a reviewer's text or can repeat the review reason they were
    briefed with (`REVIEW_TEXT_OWNERS`): the owner of the stay it began in."""
    row = req.conn.execute(
        "SELECT owner FROM sortyard.item_run"
        " WHERE workspace_id = %s AND item_id = %s AND sequence = %s",
        (req.workspace_id, item_id, dispatch),
    ).fetchone()
    return row is not None and row[0] in REVIEW_TEXT_OWNERS


@handles("getItemLog")
def get_item_log(req: Request) -> Reply:
    """The log of one dispatch's worker Jobs (owner intent I123, the job-log addendum): what
    their containers printed, as the kernel kept it. `dispatch` defaults to the item's open
    worker stay's, else its latest that has a log; `after` is the last line read. The text is
    served as it is stored: masked once, as it was written, with the one redaction (S1) every
    item read uses; but what a reviewer wrote is withheld line by line (`_log_text`, R7)."""
    item_id = load_item(req)
    after = _whole(req, "after", 0) or 0
    dispatch = _whole(req, "dispatch", 1)
    if dispatch is None:
        dispatch = log_dispatch(req.conn, req.workspace_id, item_id)
    read = (
        read_log(req.conn, req.workspace_id, item_id, dispatch, after, LOG_PAGE)
        if dispatch is not None
        else None
    )
    review = dispatch is not None and _review_text(req, item_id, dispatch)
    lines = [
        {
            **line,
            "at": line["at"].isoformat(),
            "text": _log_text(line["container"], line["text"], review),
        }
        for line in (read.lines if read else [])
    ]
    return Reply(
        200,
        {
            "item_id": item_id,
            "dispatch": dispatch,
            "lines": lines,
            "next": lines[-1]["seq"] if lines else after,
            "complete": bool(read and read.complete),
            "incomplete": bool(read and read.incomplete),
            # The item's trace (I123, traces): kept on the dispatch's log row, so a log whose
            # pod was gone before its first line still names it; else derived as getItem's.
            "trace_id": (read.trace_id if read and read.trace_id else None)
            or item_trace_id(req.workspace_id, item_id),
        },
    )


# Every stay of an item (sortyard.item_run). `detail` is what the lane runtime recorded on the
# stay, less what a check printed: a red stay's `output` (failed checks' summaries and job logs,
# stored unredacted for the fix brief) can hold any credential a check echoed, in a shape no
# pattern recognises, so it is never returned (`_shown`), nor is the prose a worker wrote having
# read it (a stuck `reason`, a finding's key and `text`, a verify report's values in any other
# shape than the worker's); a finding is shown as its blocking kind, and a stay's `finding` where
# the CI adapter wrote it, with the failed checks' names where they are configured ones
# (`_named`). Credential-shaped text left in the other strings is masked as well (`_masked`).
_ITEM_RUNS = (
    "SELECT sequence, state, state_kind, owner, limit_text AS limit, reason, from_state, cause,"
    "       entered_at, left_at, dispatch, attempt, action, deadline, detail,"
    # Whether the dispatch ran a worker Job, as recorded and never told from the stay's times or
    # cause: the launcher's record of the Job it made, or what the collector kept of one (a Job
    # whose record was not written). A log that is only open says nothing: a pass opens one for
    # every open worker stay, its Job made or not.
    "       EXISTS (SELECT 1 FROM sortyard.trace_job AS j"
    "         WHERE (j.workspace_id, j.item_id, j.dispatch)"
    "           = (r.workspace_id, r.item_id, r.dispatch))"
    "       OR EXISTS (SELECT 1 FROM sortyard.job_log AS l"
    "         WHERE (l.workspace_id, l.item_id, l.dispatch)"
    "           = (r.workspace_id, r.item_id, r.dispatch)"
    "         AND (l.lines > 0 OR l.drained <> '{}')) AS job,"
    "       (SELECT e.doc->'facts'->>'outcome' FROM sortyard.event AS e"
    "         WHERE e.id = r.event_id) AS outcome"
    " FROM sortyard.item_run AS r WHERE workspace_id = %s AND item_id = %s ORDER BY sequence"
)


MASK = redaction.MASK
_masked = redaction.masked


# Keys under which a detail holds text a check or probe printed, prose a worker wrote (a
# stuck fixer's `reason`, here and in a fix history's rounds), or the free-form message GitHub
# gave refusing a merge (a merging stay's `refusals.said`, wherever the stay's detail is kept):
# withheld from a stay's detail. A fixer is briefed with the failed checks' raw output and a
# reviewer runs the branch's code, so what either writes can repeat any credential those
# printed, in a shape no pattern recognises; GitHub's refusal can repeat what a ruleset, a
# required check or the branch's code put in it. The raw logs a decision or a red-on-base wait
# carries are stored under an `output` key (sortyard.kernel.item.logged), which every release
# withholds; `check_output`, `fixer_output` and `base_output` are where 358f800 stored them flat.
PRINTED = frozenset(
    {
        "output",
        "reason",
        "said",
        "reasons",
        "check_output",
        "fixer_output",
        "base_output",
        "review_reason",  # a person-only delivery stop's reviewer prose
    }
)
# Lists of review findings (a review's `findings`, a verify report's `new` and `noticed`, the
# `recorded` ones a verify round answers, those outside the item's scope a review noticed (plan
# item X1: a full review's `noticed`, a verify report's `outside`)): each is shown as its `kind`
# only, and only where that is one that blocks (sortyard.services.worker.BLOCKING); its `key`
# and `text`, like anything else the reviewer wrote into it, are withheld, as is the `finding`
# that names one of them, and whatever such a key holds that is not a list.
FOUND = frozenset({"findings", "new", "noticed", "recorded", "outside"})
BLOCKING = frozenset({"security", "data-loss"})  # sortyard.services.worker.BLOCKING
# A stay's `finding` is shown only in a form the CI adapter writes (sortyard.lane.github): failed
# checks (whose names `_named` then judges) or no run for a head commit. Any other is a reviewer's
# key, or text a service or worker returned, and is withheld.
NO_RUN = re.compile(r"no check run started for head [0-9a-f]{40}(?:[0-9a-f]{24})?")
FINDING_WITHHELD = "withheld (not a form the CI adapter writes)"
# A need (G3: a worker's missing-dependency, the needs a planning stage asks about) is shown
# only as a name; anything else a worker could have put there is withheld.
NEEDS = frozenset({"need", "needs"})
NEED_WITHHELD = "withheld (not a need's name)"
# What a verify report counts, copied from the worker's termination message as it came: shown
# only in the shapes the worker gives them, `fixed` one "0" or "1" per recorded finding and the
# others whole numbers; any other value is withheld.
BITS = re.compile(r"[01]*")
COUNTS = frozenset({"dropped", "noticed_dropped"})


def _closed(value: Any) -> Any:
    """What a person's answer closed (D3: `{"answer", "findings", "follow_up", "held"}`), in the
    shapes the kernel writes it: the answer and the follow-up as text, the findings as their
    places, the held review of a fix's diff as its stay."""
    if not isinstance(value, dict):
        return {}
    shown: dict[str, Any] = {}
    if isinstance(value.get("answer"), str):
        shown["answer"] = value["answer"]
    places = value.get("findings")
    if isinstance(places, list):
        shown["findings"] = [n for n in places if isinstance(n, int) and not isinstance(n, bool)]
    if isinstance(value.get("follow_up"), str):
        shown["follow_up"] = value["follow_up"]
    held = value.get("held")  # the held review of a fix's diff it closed, by its stay
    if isinstance(held, int) and not isinstance(held, bool):
        shown["held"] = held
    return shown


def _kept(key: str, inner: Any) -> bool:
    """Whether `inner`, a detail's entry under `key`, is shown at all."""
    if key in PRINTED:
        return False
    if key in COUNTS:
        return isinstance(inner, int) and not isinstance(inner, bool)
    if key == "fixed":
        return isinstance(inner, str) and BITS.fullmatch(inner) is not None
    return True


def _shown(value: Any) -> Any:
    """`value` (a stored detail) without what a check printed or a worker wrote, at any depth:
    `PRINTED`, all but a blocking kind of each finding under `FOUND`, a `finding` not in a form
    the CI adapter writes, and verify counts not in the worker's shapes."""
    if isinstance(value, dict):
        return {
            key: _closed(inner)
            if key == "closed"
            else _found(inner)
            if key in FOUND
            else _finding(inner)
            if key == "finding"
            else _need(inner)
            if key in NEEDS
            else _shown(inner)
            for key, inner in value.items()
            if _kept(key, inner)
        }
    if isinstance(value, list):
        return [_shown(inner) for inner in value]
    return value


def _need(value: Any) -> Any:
    """A need, or a list of them, as names (`redaction.need_name`): a worker reports a need it
    found missing, and may copy it from what a check printed; any other text is withheld."""
    if isinstance(value, list):
        return [_need(inner) for inner in value]
    return value if redaction.need_name(value) else NEED_WITHHELD


def _found(value: Any) -> Any:
    """A list of findings as each one's blocking `kind`. Anything else is what the worker wrote
    in place of the list (a verify report's `new` is taken as it came): withheld, as `[]`."""
    if not isinstance(value, list):
        return []
    return [
        {"kind": found["kind"]} if found.get("kind") in BLOCKING else {}
        for found in value
        if isinstance(found, dict)
    ]


def _finding(value: Any) -> Any:
    """A stay's `finding` where the CI adapter wrote it, else `FINDING_WITHHELD`."""
    if isinstance(value, str) and (value.startswith(CHECKS_FAILED) or NO_RUN.fullmatch(value)):
        return value
    return FINDING_WITHHELD


# The check names a CI or merge stay records (`failed`, `checks`, and a finding or wait that begins
# `checks failed: `) are shown only where the stay's detail says they are configured ones
# (`checks_configured`, as sortyard.lane.github records it): with none configured they are the
# names GitHub reported for the head's runs, text the branch's code chose, so they are withheld,
# as they are in a detail that does not say (an older stay's, a fix history's round).
CHECKS_CONFIGURED = "checks_configured"  # sortyard.lane.github.CHECKS_CONFIGURED
CHECKS_FAILED = "checks failed: "  # sortyard.lane.github.CHECKS_FAILED
NAMES = frozenset({"failed", "checks", "base_failed"})
NAMES_WITHHELD = CHECKS_FAILED + "names withheld (reported by GitHub, not configured)"


def _named(value: Any) -> Any:
    """`value` (a stored detail) without check names not marked configured, at any depth."""
    if isinstance(value, list):
        return [_named(inner) for inner in value]
    if not isinstance(value, dict):
        return value
    if value.get(CHECKS_CONFIGURED) is True:
        return {key: inner if key in NAMES else _named(inner) for key, inner in value.items()}
    return {
        key: NAMES_WITHHELD
        if isinstance(inner, str) and inner.startswith(CHECKS_FAILED)
        else _named(inner)
        for key, inner in value.items()
        if key not in NAMES
    }


# Findings a review noticed outside the item's scope (plan item X1), wherever a detail holds
# them: served by blocking kind alone, never their text or anchors (`_found`).
NOTICED = frozenset({"noticed", "outside"})


_HEAD = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _proof_entry(entry: Any) -> dict[str, Any] | None:
    """One proof entry as served: its kind and command (masked), and, as the worker ran it
    (T1), its exit status and the head it ran on. What the command printed stays on the record."""
    if not isinstance(entry, dict):
        return None
    shown: dict[str, Any] = {
        k: _masked(entry[k]) for k in ("what", "command") if isinstance(entry.get(k), str)
    }
    if type(entry.get("exit")) is int:
        shown["exit"] = entry["exit"]
    if isinstance(entry.get("head"), str) and _HEAD.fullmatch(entry["head"]):
        shown["head"] = entry["head"]
    return shown


def _evidence(value: Any) -> Any:
    """`value` (an item's detail, or a workflow event of its timeline) with worker evidence
    (SY-DEC-043) cut to what may be served, at any depth: a build's `proof` as each entry's
    `what` and `command` (masked) and the worker's `exit` and `head` (T1), a fix's `answers` as
    their `codes`, the findings noticed outside the scope as their blocking kinds; anything
    else under those keys is withheld.
    What a command printed and what a fixer wrote can repeat a credential, and are kept on the
    item's record, not served. An amendment's inputs are not evidence: the
    timeline serves amendment events as recorded (`_served`)."""
    if isinstance(value, list):
        return [_evidence(inner) for inner in value]
    if not isinstance(value, dict):
        return value
    shown: dict[str, Any] = {}
    for key, inner in value.items():
        if key == "proof":
            shown[key] = [_proof_entry(p) for p in (inner if isinstance(inner, list) else [])]
            shown[key] = [p for p in shown[key] if p is not None]
        elif key in NOTICED:  # findings outside the scope (X1): by blocking kind, as `FOUND`
            shown[key] = _found(inner)
        elif key == "answers":
            codes = inner.get("codes") if isinstance(inner, dict) else None
            valid = isinstance(codes, str) and ANSWER_TEXT.fullmatch(codes) is not None
            shown[key] = {"codes": codes} if valid else {}
        else:
            shown[key] = _evidence(inner)
    return shown


def redacted(detail: Any) -> Any:
    """A stored detail as every item read serves it: getItem, getItemTimeline, listItemRuns and
    getItemFindings (audit of 2026-12-07, S1: one function, so no read serves less redacted
    text than another). Worker evidence is cut to what may be served (`_evidence`); what a
    check printed or a worker wrote is withheld at any depth (`_shown`: PRINTED, findings by
    blocking kind, a `finding` not in the CI adapter's form); check names not configured are
    withheld (`_named`); and every credential-shaped string left is masked (`_masked`). A
    stage run's record (`stage_run`, SY-DEC-028 (3)) names the credential it resolved by id and
    scope, never a value: its fields are served by name (each value still masked), not withheld
    as their names (`credential_id`, ...) would have them."""
    shown = _masked(_named(_shown(_evidence(detail))))
    run = detail.get("stage_run") if isinstance(detail, dict) else None
    if isinstance(shown, dict) and isinstance(run, dict):
        shown["stage_run"] = {key: _masked(value) for key, value in run.items()}
        # Why a run stopped is the item's readers' to see; a personal credential's id in it
        # (a personal pin that stopped the stage) is not, whoever's run it is.
        reason = shown["stage_run"].get("credential_detail")
        if isinstance(reason, str):
            shown["stage_run"]["credential_detail"] = slots.withhold_personal(reason)
    return shown


# The Events whose facts are a person's inputs (an amendment, and an answer's new input version:
# spec, scope, links), previous and new, as given: masked, never cut as workflow evidence.
_INPUT_EVENTS = frozenset({"amend", "answer"})


def _questions(facts: dict[str, Any]) -> dict[str, Any]:
    """A transition's facts with the detail of the question it carries `redacted`: a decision
    (and a request) carries the stay it came from, a red one's failed checks' raw output and an
    unrelated-failure decision's check and fixer logs among it."""
    shown = dict(facts)
    for key in ("decision", "request"):
        held = shown.get(key)
        if not isinstance(held, dict):
            continue
        question = held.get("question")
        if isinstance(question, dict) and "detail" in question:
            shown[key] = {**held, "question": {**question, "detail": redacted(question["detail"])}}
    question = shown.get("question")
    if isinstance(question, dict) and "detail" in question:
        shown["question"] = {**question, "detail": redacted(question["detail"])}
    return shown


def _served(entry: Any) -> Any:
    """A timeline entry as served (audit S1). An Event of a person's inputs (an amendment, an
    answer's input version) is served as recorded, credential-shaped text masked. An escalation
    carries the stay's whole detail as its facts (sortyard.lane.runtime): its facts are
    `redacted`, as the stay's detail is in every read. Any other has its worker evidence cut and
    the detail of the question it carries `redacted`; credential-shaped text left is masked."""
    transition = entry.get("transition") if isinstance(entry, dict) else None
    name = transition.get("name") if isinstance(transition, dict) else None
    if not isinstance(entry, dict) or name in _INPUT_EVENTS:
        return _masked(entry)
    facts = entry.get("facts")
    if isinstance(facts, dict):
        facts = redacted(facts) if name == "escalation" else _questions(_evidence(facts))
        entry = {**entry, "facts": facts}
    return _masked(entry)


def _own_runs(value: Any, caller: Doc) -> Any:
    """`value` (a stored detail) with the id of each stage run's personal credential
    (`stage_run`, SY-DEC-028 (3)) withheld, at any depth, unless the caller is the principal
    the run is bound to: a personal credential is its owner's alone, and an item's reader may
    be anyone of the workspace."""
    if isinstance(value, list):
        return [_own_runs(inner, caller) for inner in value]
    if not isinstance(value, dict):
        return value
    own = caller.get("kind") == "operator" and caller.get("id")
    shown = {key: _own_runs(inner, caller) for key, inner in value.items()}
    run = shown.get("stage_run")
    if (
        isinstance(run, dict)
        and run.get("credential_scope") == "personal"
        and (not own or run.get("principal_id") != own)
    ):
        shown["stage_run"] = {**run, "credential_id": None}
    return shown


def _when(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@handles("listItemRuns")
def list_item_runs(req: Request) -> Reply:
    """Every stay of one item in sequence order: owner, limit, dispatch, attempt and detail, and a
    reviewing stay's verdict as getItemFindings reads it (the worker reports it as the stay's
    outcome, not in its detail): one reading, so the two reads never disagree on a review."""
    item_id = load_item(req)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(_ITEM_RUNS, (req.workspace_id, item_id)).fetchall()
    # The rounds are read from what getItemFindings reads of each stay (audit S1), never more.
    verdicts = {
        r["sequence"]: r["verdict"]
        for r in finding_rounds([{**row, "detail": redacted(row["detail"])} for row in rows])
        if "verdict" in r
    }
    runs = [
        {
            **{key: value for key, value in row.items() if key != "outcome"},
            "entered_at": _when(row["entered_at"]),
            "left_at": _when(row["left_at"]),
            "deadline": _when(row["deadline"]),
            "detail": redacted(_own_runs(row["detail"] or {}, req.actor)),
            "verdict": verdicts.get(row["sequence"]),
        }
        for row in rows
    ]
    return Reply(200, {"items": runs})


# Stays across the items of one project (listRuns, sy-api-runs): what a dashboard lists of
# runs, newest first. Each stay is named by its item and place and carries its state, owner,
# dispatch, attempt and times, never its detail, reason, limit or cause: reviewer-written text
# is read only through the item's own reads (R7), and none of these columns holds any.
_RUNS = (
    "SELECT r.item_id, i.title, r.sequence, r.state, r.state_kind, r.owner, r.dispatch,"
    "       r.attempt, r.entered_at, r.left_at, r.deadline"
    " FROM sortyard.item_run AS r"
    " JOIN sortyard.item AS i ON (i.workspace_id, i.id) = (r.workspace_id, r.item_id)"
    " WHERE r.workspace_id = %s AND i.project_id = %s"
    "   AND (%s::text IS NULL OR r.state = %s::text)"
    "   AND (%s::boolean IS NULL OR (r.left_at IS NULL) = %s::boolean)"
    "   AND (%s::timestamptz IS NULL OR r.entered_at >= %s::timestamptz)"
    " ORDER BY r.entered_at DESC, r.item_id DESC, r.sequence DESC LIMIT %s OFFSET %s"
)
#: An RFC 3339 date-time (section 5.6): a date, a time with seconds (60 only for a leap second)
#: and any number of fraction digits, and a zone offset (Z, or hours 00-23 and minutes 00-59).
RFC3339 = re.compile(
    r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})[Tt ]"
    r"(?P<hour>[0-9]{2}):(?P<minute>[0-9]{2}):(?P<second>[0-9]{2})(?:\.(?P<fraction>[0-9]+))?"
    r"(?:[Zz]|(?P<sign>[+-])(?P<off_hour>[0-9]{2}):(?P<off_minute>[0-9]{2}))"
)
_SINCE = "since is an RFC 3339 date-time with a zone offset"


# The UTC days that ended with a leap second (IERS Bulletin C, 1972-06-30 to 2016-12-31; none
# announced since): RFC 3339 allows second 60 only at the end of one of them.
LEAP_SECOND_DAYS = frozenset(
    date.fromisoformat(day)
    for day in (
        "1972-06-30", "1972-12-31", "1973-12-31", "1974-12-31", "1975-12-31", "1976-12-31",
        "1977-12-31", "1978-12-31", "1979-12-31", "1981-06-30", "1982-06-30", "1983-06-30",
        "1985-06-30", "1987-12-31", "1989-12-31", "1990-12-31", "1992-06-30", "1993-06-30",
        "1994-06-30", "1995-12-31", "1997-06-30", "1998-12-31", "2005-12-31", "2008-12-31",
        "2012-06-30", "2015-06-30", "2016-12-31",
    )
)  # fmt: skip


class AfterAll(Exception):
    """A `since` whose cutoff falls after the latest instant the server can represent: no stay
    is at or after it."""


def _since(raw: str | None) -> datetime | None:
    """`since` as the earliest instant Postgres can hold that is not before it: a fraction finer
    than a microsecond rounds up, so `entered_at >= since` keeps exactly the stays at or after
    the time asked; a leap second (:60, only at the end of a UTC day in LEAP_SECOND_DAYS) is the
    instant after the minute's last, as Postgres reads it. Every field is checked against its
    range; nothing out of range is normalized. The offset is applied before rounding; a cutoff
    after the latest representable instant raises AfterAll, one before the earliest is it."""
    if raw is None:
        return None
    found = RFC3339.fullmatch(raw)
    if found is None:
        raise store.bad_request(_SINCE)
    hour, minute, second = (int(found[k]) for k in ("hour", "minute", "second"))
    offset = timedelta(0)
    if found["sign"]:
        off_hour, off_minute = int(found["off_hour"]), int(found["off_minute"])
        if off_hour > 23 or off_minute > 59:
            raise store.bad_request(_SINCE)
        offset = timedelta(hours=off_hour, minutes=off_minute)
        if found["sign"] == "-":
            offset = -offset
    if second > 60:
        raise store.bad_request(_SINCE)
    fraction = found["fraction"] or ""
    micro = int(fraction[:6].ljust(6, "0"))
    finer = fraction[6:].strip("0") != ""
    # Year 0000 is valid RFC 3339 but not a Python year: read it 400 years on (the Gregorian
    # calendar repeats every 400 years, exactly 146097 days) and move the instant back after
    # the offset is applied, so the local year never limits a UTC cutoff Python can hold.
    date_text, shift = found["date"], timedelta(0)
    if date_text.startswith("0000-"):
        date_text, shift = "0400" + date_text[4:], timedelta(days=146097)
    try:
        local = datetime.fromisoformat(date_text).replace(
            hour=hour, minute=minute, second=min(second, 59), microsecond=micro, tzinfo=UTC
        )
    except ValueError:
        raise store.bad_request(_SINCE) from None
    try:
        when = local - offset - shift
    except OverflowError:
        # Past either end of Python's range; no leap second is near either end.
        if second == 60:
            raise store.bad_request(_SINCE) from None
        if local.year > 5000:  # past the end, not the start
            raise AfterAll from None
        return datetime.min.replace(tzinfo=UTC)  # before every stay, as the instant asked is
    if second == 60:  # the leap second: the minute's end, its next instant in Postgres
        if (when.hour, when.minute) != (23, 59) or when.date() not in LEAP_SECOND_DAYS:
            raise store.bad_request(_SINCE)
        return when.replace(microsecond=0) + timedelta(seconds=1)
    if finer:
        try:
            when += timedelta(microseconds=1)
        except OverflowError:
            raise AfterAll from None
    return when


@handles("listRuns")
def list_runs(req: Request) -> Reply:
    """The stays of one project's items, newest first and a page at a time; `open`, `state` and
    `since` keep some. A stay's detail is never served here (R7): the item reads serve it."""
    project_id = req.query.get("project_id")
    if not project_id:
        raise store.bad_request("project_id is required")
    in_project_scope(req.principal, project_id)
    state = req.query.get("state")
    if state == "":
        raise store.bad_request("state names a state")
    raw_open = req.query.get("open")
    if raw_open not in (None, "true", "false"):
        raise store.bad_request("open is true or false")
    is_open = None if raw_open is None else raw_open == "true"
    try:
        since = _since(req.query.get("since"))
    except AfterAll:
        store.Page.parse(req.query)  # a bad page is still refused
        return Reply(200, {"items": [], "next_cursor": None})
    paging = store.Page.parse(req.query)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            _RUNS,
            (
                req.workspace_id,
                project_id,
                state,
                state,
                is_open,
                is_open,
                since,
                since,
                paging.limit + 1,
                paging.offset,
            ),
        ).fetchall()
    runs = [
        {
            **row,
            "entered_at": _when(row["entered_at"]),
            "left_at": _when(row["left_at"]),
            "deadline": _when(row["deadline"]),
        }
        for row in rows[: paging.limit]
    ]
    more = len(rows) > paging.limit
    return Reply(200, {"items": runs, "next_cursor": paging.cursor_after(len(runs), more)})


# An item's findings, round by round (getItemFindings; the plan's R1, the owner's convergence
# signal: open findings should fall round on round to zero). Read from the item's stays: a
# review's findings are the detail of the fixing stay it sent the item to, a verify round's report
# is kept on its reviewing stay as it closes (sortyard.kernel.item), and a fix's answers
# (SY-DEC-043) are the detail of the stay the fix left for. Served as the listItemRuns rules
# allow: each finding by its place and its blocking kind, an answer by its code, never a key,
# a text or a reason a worker wrote.
ANSWER_CODES = {
    "f": "fixed",
    "a": "already-fixed",
    "s": "stale",
    "d": "disagree",
    "u": "unrelated-failure",  # a failing check's, not a finding's (sy-red-on-base)
}
SETTLED = frozenset({"fixed", "already-fixed", "stale"})  # sortyard.services.worker.SETTLED
CONFLICTS = re.compile(r"c(\d+)")
# A fix's `answers.codes` as the worker writes them: one code per finding, by comma.
ANSWER_TEXT = re.compile(r"(?:[fasdu-]|c\d{1,4})(?:,(?:[fasdu-]|c\d{1,4}))*")
# `outcome`: what the stay before it ended with, as the ledger recorded the transition (a fixed
# word of the state table), which alone tells an approval from a head that moved.
_FINDING_RUNS = (
    "SELECT r.sequence, r.state, r.from_state, r.cause, r.entered_at, r.left_at, r.dispatch,"
    "       r.detail, e.doc->'facts'->>'outcome' AS outcome"
    " FROM sortyard.item_run AS r LEFT JOIN sortyard.event AS e ON e.id = r.event_id"
    " WHERE r.workspace_id = %s AND r.item_id = %s ORDER BY r.sequence"
)
#: The review outcomes that are a verdict (sortyard.kernel.item.VERDICTS), and the states a
#: verdict leads to on a stay with no recorded outcome.
APPROVED, VERDICTS = "approved", ("approved", "findings")
VERDICT_STATES = ("fixing", "merging", "checking-after-fix")


def finding_stays(conn: Conn, tenant: str, item: str) -> list[dict[str, Any]]:
    """An item's stays in order, each detail `redacted`, for `finding_rounds`: the item's
    findings path (R7) for a reader inside Sortyard, with what getItemFindings reads."""
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(_FINDING_RUNS, (tenant, item)).fetchall()
    return [{**row, "detail": redacted(row["detail"])} for row in rows]


def _kind(found: Any) -> str | None:
    kind = found.get("kind") if isinstance(found, dict) else None
    return kind if kind in BLOCKING else None


def _answer(code: str) -> dict[str, Any]:
    """One finding's answer from its code in a fix's `answers.codes` (sortyard.services.worker)."""
    if code in ANSWER_CODES:
        return {"answer": ANSWER_CODES[code]}
    if matched := CONFLICTS.fullmatch(code):
        return {"answer": "conflicts-with", "with": int(matched.group(1))}
    return {"answer": None}  # "-": no valid answer


def _head(detail: Mapping[str, Any]) -> str | None:
    head = detail.get("head")
    return (
        head
        if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", head)
        else None
    )


def _listed(value: Any) -> list[dict[str, Any]]:
    """A list of findings by place and blocking kind; anything else as none."""
    found = value if isinstance(value, list) else []
    return [{"index": i, "kind": _kind(f)} for i, f in enumerate(found)]


#: The answers by which a person closes a fix's open findings (D3), as getItemFindings serves them.
PERSON_CLOSED = ("waive", "defer", "accept-out-of-scope")


def _person_closed(rounds: list[dict[str, Any]], detail: Mapping[str, Any]) -> None:
    """Mark the findings a person's answer closed (D3: `closed` on the stay the answer sent the
    item to, by their places in the last fix round's findings) on that round, which then counts
    them as no longer open."""
    closed = detail.get("closed")
    fixes = [r for r in rounds if r["kind"] == "fix"]
    if not isinstance(closed, dict) or closed.get("answer") not in PERSON_CLOSED:
        return
    # A held review of a fix's diff (rule fix-diff-review) is closed only by the answer that
    # names it (`held`: the decision stay it went to); any other closes the last fix's.
    named = closed.get("held")
    held = next((r for r in rounds if named is not None and r.get("_held") == named), None)
    if named is not None and held is None:
        return
    if not fixes and held is None:
        return
    places = {n for n in closed.get("findings") or [] if isinstance(n, int)}
    last = held if held is not None else fixes[-1]
    for found in last["findings"]:
        if found["index"] in places:
            found["closed"] = closed["answer"]
    if last["open"] is not None:
        last["open"] = sum(
            f.get("answer") not in SETTLED and "closed" not in f for f in last["findings"]
        )


def finding_rounds(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The review, verify and fix rounds of an item's stays (in sequence order), each with its
    findings and how many were open after it.

    A review round ends a reviewing stay with a verdict: the item goes on to fixing (findings)
    or merging (approved; the checks, on a table that reviews before CI), or to the decision
    when the workflow stops a repeat of work already done (no-progress), which keeps the
    review's findings on that stay. A fix round is the work of the fixing stay those findings
    went to, followed by its dispatch: a person's request
    interrupts a stay without ending the work, and a resume carries it on in a new stay of the
    same dispatch. The fix ends with the first stay its work leaves for by any other cause; its
    answers (SY-DEC-043) are on that stay."""
    rounds: list[dict[str, Any]] = []
    handed: dict[str, Any] | None = None  # the round whose findings the open fix answers
    fix: Mapping[str, Any] | None = None  # the fixing stay that work began in
    for n, row in enumerate(rows):
        detail = row["detail"] if isinstance(row["detail"], dict) else {}
        _person_closed(rounds, detail)
        before = rows[n - 1] if n else None
        if before is None:
            continue
        if (
            fix is not None
            and before["state"] == "fixing"
            and before["dispatch"] == fix["dispatch"]
            and row["cause"] != "request"
        ):
            assert handed is not None
            answers = detail.get("answers") if row["cause"] == "outcome" else None
            codes = answers.get("codes") if isinstance(answers, dict) else None
            head = _head(detail)
            entry: dict[str, Any] = {
                "kind": "fix",
                "sequence": fix["sequence"],
                "head": head,
                "at": _when(before["left_at"]),
                "committed": None
                if head is None or handed["head"] is None
                else head != handed["head"],
                "to": row["state"],
                "findings": [dict(f) for f in handed["findings"]],
                "open": None,
            }
            if isinstance(codes, str) and ANSWER_TEXT.fullmatch(codes):
                given = codes.split(",")
                for i, found in enumerate(entry["findings"]):
                    found |= _answer(given[i] if i < len(given) else "-")
                entry["open"] = sum(f["answer"] not in SETTLED for f in entry["findings"])
            rounds.append(entry)
            handed, fix = None, None
            continue
        # An approval may lead to the checks (a table that reviews before CI), not to the merge.
        said = row.get("outcome")
        verdict = row["cause"] == "outcome" and (
            said in VERDICTS
            or row["state"] in (VERDICT_STATES if said is None else ("fixing", "merging"))
        )
        approved = row["state"] == "merging" or said == APPROVED
        approved = approved or (said is None and row["state"] == "checking-after-fix")
        # A review of a fix's diff that held findings for a person (rule fix-diff-review).
        held = row["state"] == "decision" and detail.get("rule") == policies.FIX_DIFF_RULE
        verdict = verdict or held
        report = before["detail"] if isinstance(before["detail"], dict) else {}
        # A plain retry's approval (sy-plain-retry-fresh-review) is no verdict: its stay ended
        # as at its limit, with what it noticed kept on its own run, listed as its round's.
        kept = row["cause"] == "limit" and "fixed" not in report and bool(report.get("noticed"))
        if before["state"] != "reviewing" or not (verdict or kept or row["cause"] == NO_PROGRESS):
            continue
        plain = kept and not verdict and row["cause"] != NO_PROGRESS
        found = _listed(detail.get("findings")) if not approved and not plain else []
        entry = {
            "kind": "verify" if "fixed" in report else "review",
            "sequence": before["sequence"],
            "head": _head(report) or _head(detail),
            "at": _when(before["left_at"]),
            "verdict": "findings" if found else "approved",
            "findings": found,
            "open": len(found),
        }
        if held:  # a person's closing answer that names it closes these (`_person_closed`)
            entry["_held"] = row["sequence"]
        if "fixed" in report:  # a verify round: the recorded findings it judged, and others
            bits = str(report.get("fixed") or "")
            entry["recorded"] = [
                {**f, "fixed": bits[f["index"] : f["index"] + 1] == "1"}
                for f in _listed(report.get("recorded"))
            ]
            entry["noticed"] = _listed(report.get("noticed"))
        if plain:  # its noticed, at the places the filer gives them
            entry["noticed"] = _listed(report.get("noticed"))
        # Findings anchored outside the item's scope (plan item X1): noticed, never worked.
        if outside := [*(detail.get("noticed") or []), *(report.get("outside") or [])]:
            entry["noticed"] = [*entry.get("noticed", []), *_listed(outside)]
        if isinstance(dropped := detail.get("dropped"), int) and dropped > 0:
            entry["dropped"] = dropped
        rounds.append(entry)
        # Findings sent to a fix open a fix round; a stopped repeat (no-progress) sends none.
        handed, fix = (entry, row) if found and row["state"] == "fixing" else (None, None)
    return [
        {"round": i, **{k: v for k, v in entry.items() if k != "_held"}}
        for i, entry in enumerate(rounds, 1)
    ]


DISPOSITIONS = ("accepted", "revise", "unaccepted")
#: What stands for a delivery review's reason: that it gave one, never its words (R7).
REASON_WITHHELD = "withheld (a reviewer's words)"


def delivery_rounds(rows: Sequence[Mapping[str, Any]], after: int) -> list[dict[str, Any]]:
    """A non-code item's delivery reviews (sy-noncode-delivery-jobs, R7): each review stay's
    committed disposition and, where it gave a reason, that it did (`REASON_WITHHELD`): the
    reviewer's prose is served by no read. Numbered on from the item's other rounds."""
    found: list[dict[str, Any]] = []
    for n, row in enumerate(rows):
        detail = row["detail"] if isinstance(row["detail"], dict) else {}
        before = rows[n - 1] if n else None
        if before is None or row["cause"] != "outcome":
            continue
        if detail.get("disposition") not in DISPOSITIONS or detail.get("phase") != before["state"]:
            continue
        entry: dict[str, Any] = {
            "kind": "delivery-review",
            "sequence": before["sequence"],
            "at": _when(before["left_at"]),
            "verdict": detail["disposition"],
            "findings": [],
            "open": None,
        }
        # A person-only stop keeps the reviewer's prose under `review_reason`
        # (sortyard.lane.worker.REVIEW_REASON).
        reason = detail.get("review_reason") or detail.get("reason")
        if isinstance(reason, str) and reason:
            entry["reason"] = REASON_WITHHELD
        found.append({"round": after + len(found) + 1, **entry})
    return found


@handles("getItemFindings")
def get_item_findings(req: Request) -> Reply:
    """An item's review, verify and fix rounds, each with its findings, their answers and the
    findings left open after it: the convergence of its reviews."""
    item_id = load_item(req)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(_FINDING_RUNS, (req.workspace_id, item_id)).fetchall()
    # Read through the one redaction every item read uses (audit S1): the rounds are built
    # from what listItemRuns would serve of each stay, never from more.
    rounds = finding_rounds([{**row, "detail": redacted(row["detail"])} for row in rows])
    known = [r["open"] for r in rounds if r["open"] is not None]
    rounds += delivery_rounds(rows, len(rounds))
    return Reply(
        200,
        {"item_id": item_id, "open": known[-1] if known else None, "rounds": rounds},
    )


_ITEM = (
    "SELECT i.id, i.project_id, i.milestone_id, i.title, i.risk_tier, s.lane, s.repository,"
    "       s.base, s.needs, COALESCE(v.spec, s.spec) AS spec, {scope} AS scope, v.priority,"
    "       CASE WHEN s.item_id IS NOT NULL THEN COALESCE(v.version, 1) END AS input_version,"
    "       {definitions} AS definitions, i.state, i.state_kind, i.owner,"
    "       i.limit_text AS limit,"
    "       i.reason, i.entered_at, r.detail,"
    "       ARRAY(SELECT l.blocked_by FROM sortyard.item_link AS l"
    "         WHERE (l.workspace_id, l.item_id) = (i.workspace_id, i.id) ORDER BY 1) AS blocked_by,"
    "       ARRAY(SELECT l.item_id FROM sortyard.item_link AS l"
    "         WHERE (l.workspace_id, l.blocked_by) = (i.workspace_id, i.id) ORDER BY 1) AS blocks"
    " FROM sortyard.item AS i"
    " LEFT JOIN sortyard.item_spec AS s ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
    "{inputs}"
    " LEFT JOIN sortyard.item_run AS r"
    "   ON (r.workspace_id, r.item_id, r.sequence) = (i.workspace_id, i.id, i.sequence)"
    " WHERE i.workspace_id = %s AND i.id = %s"
)


@handles("getSession")
def get_session(req: Request) -> Reply:
    """What the bearer token is: its workspace, role, actor and scope. Never the token.

    For a signed-in person the answer also carries ``identity``, the sign-in values first-owner
    redemption compares (SY-DEC-028 (4).3): the ``issuer`` and ``subject`` their principal is
    keyed by, and their ``email``/``email_verified`` hints. ``sortyard auth whoami`` prints them,
    so a declarer can name the right ``--issuer`` and ``--email`` or ``--subject``. An operator or
    service-account token names no sign-in principal, so it carries no ``identity``.

    A break-glass operator token's answer carries ``on_behalf_of``, the accountable human it was
    issued for: the console says on every screen whose break-glass session it is; and
    ``token_id``, the id the token is listed and revoked by (never its secret): the tokens of one
    role binding share their actor, and a name is only typed, so it alone tells them apart."""
    principal = req.principal
    expires = principal.expires_at
    assert expires is not None
    body: dict[str, Any] = {
        "workspace_id": principal.workspace_id,
        "role": principal.role,
        "actor": dict(principal.actor),
        "project_id": principal.project_id,
        "expires_at": expires.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }
    identity = session_identity(req.conn, principal)
    if identity is not None:
        body["identity"] = identity
    if principal.break_glass and principal.on_behalf_of is not None:
        body["on_behalf_of"] = dict(principal.on_behalf_of)
        body["token_id"] = principal.token_id
    return Reply(200, body)


def session_identity(conn: Conn, principal: auth.Principal) -> dict[str, Any] | None:
    """The sign-in identity of a session caller — the ``issuer`` and ``subject`` their principal
    is keyed by (SY-DEC-028 (1).2) and the ``email`` hint — or None for a token with no sign-in
    principal (an operator or service-account token). These are the values first-owner redemption
    compares (`principals._matches`: the declared issuer, and the declared subject if one was
    declared, else the declared email asserted verified). Read from how the caller authenticated:
    a session's token id is prefixed `session-`, and its actor is the human principal. Whether an
    email was asserted verified is a per-sign-in hint the principal does not keep, so it is not
    reported here; the declarer uses `--subject` for an issuer that verifies no email."""
    if principal.actor.get("kind") != "operator" or not principal.token_id.startswith(
        principals.SESSION_ID_PREFIX
    ):
        return None
    row = conn.execute(
        "SELECT issuer, subject, email FROM sortyard.principal WHERE id = %s",
        [str(principal.actor.get("id") or "")],
    ).fetchone()
    if row is None:
        return None
    return {"issuer": row[0], "subject": row[1], "email": row[2]}


@handles("renewSession")
def renew_session(req: Request) -> Reply:
    """A filer token for a fresh one of the same binding; the presented token keeps working
    until its own expiry (SY-DEC-035). Answers the new token and its expiry, nothing else."""
    issued = auth.renew_filer_token(req.conn, req.principal, req.token_ttl_seconds)
    body = issued.body()
    return Reply(201, {"token": body["token"], "expires_at": body["expires_at"]})


# --- the provider configuration (owner intent I96) ------------------------------------------
#
# Which provider, model and effort each kind of work runs on. Worker Jobs of kind build, fix and
# review use it where the chart has a template for the provider (SORTYARD_WORKER_PROVIDERS lists
# them): `applied: true`. Otherwise the Job runs kernel.worker.agents and the entry says why.
# No view Job runs yet, so a view entry is never applied.

PROVIDER_STAGES = ("build", "fix", "review", "view")
PROVIDERS = providers.HARNESSES
EFFORTS = ("low", "medium", "high")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
#: What a stage runs on when nothing is stored: (provider, model, effort).
PROVIDER_DEFAULTS: dict[str, tuple[str, str, str | None]] = {
    "build": ("claude", "opus", None),
    "fix": ("claude", "opus", None),
    "review": ("codex", "gpt-6.2-sol", "high"),
    "view": ("claude", "opus", None),
}
_PROVIDER_ROW = (
    "SELECT stage, provider, model, effort, updated_by, updated_at"
    " FROM sortyard.provider_config WHERE workspace_id = %s"
)


def _provider_entry(stage: str, row: Mapping[str, Any] | None) -> Doc:
    entry = _stored_entry(stage, row)
    if stage == "view":
        why = "no view Jobs yet"
    elif entry["provider"] in os.environ.get("SORTYARD_WORKER_PROVIDERS", "").split(","):
        return {**entry, "applied": True, "reason": None}
    else:
        why = f"the chart has no kernel.worker.providers.{entry['provider']} template: Jobs run "
        why += f"kernel.worker.agents.{stage}, and fail when it has none"
    return {**entry, "reason": why}


def _stored_entry(stage: str, row: Mapping[str, Any] | None) -> Doc:
    if row is None:
        provider, model, effort = PROVIDER_DEFAULTS[stage]
        return {
            "stage": stage,
            "provider": provider,
            "model": model,
            "effort": effort,
            "source": "default",
            "applied": False,
            "updated_by": None,
            "updated_at": None,
        }
    return {
        "stage": stage,
        "provider": row["provider"],
        "model": row["model"],
        "effort": row["effort"],
        "source": "stored",
        "applied": False,
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"].astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }


def _provider_value(entry: Doc) -> Doc:
    return {k: entry[k] for k in ("provider", "model", "effort")}


@handles("getProviderConfig")
def get_provider_config(req: Request) -> Reply:
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = {r["stage"]: r for r in cursor.execute(_PROVIDER_ROW, (req.workspace_id,))}
    return Reply(
        200, {"items": [_with_kinds(_provider_entry(s, rows.get(s))) for s in PROVIDER_STAGES]}
    )


def _with_kinds(entry: Doc) -> Doc:
    """The entry with the provider kinds its provider runs on (`sortyard.providers.KINDS`),
    whether applied or not; none for view, which runs on no model credential."""
    harness = None if entry["stage"] == "view" else entry["provider"]
    return {**entry, "kinds": providers.kinds_of(harness)}


@handles("updateProviderConfig")
def update_provider_config(req: Request) -> Reply:
    workspace_wide(req.principal, "the provider configuration")
    stage = req.params["stage"]
    if stage not in PROVIDER_STAGES:
        raise unprocessable(f"stage must be one of {list(PROVIDER_STAGES)}")
    body = object_body(req)
    closed(body, {"provider", "model", "effort"}, ("provider", "model"))
    provider, model, effort = body["provider"], body["model"], body.get("effort")
    if provider not in PROVIDERS:
        raise unprocessable(f"provider must be one of {list(PROVIDERS)}")
    if effort is not None and effort not in EFFORTS:
        raise unprocessable(f"effort must be one of {list(EFFORTS)} or null")
    if not isinstance(model, str) or _MODEL.fullmatch(model) is None:
        raise unprocessable("model must be a non-empty token (letters, digits and . _ : / -)")
    # The previous value is read under the lock the upsert is made under, so concurrent writes
    # (a first write too, when there is no row to lock) audit what they actually replaced.
    req.conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"provider_config:{req.workspace_id}:{stage}",),
    )
    with req.conn.cursor(row_factory=dict_row) as cursor:
        before = _provider_entry(
            stage,
            cursor.execute(_PROVIDER_ROW + " AND stage = %s", (req.workspace_id, stage)).fetchone(),
        )
        row = cursor.execute(
            "INSERT INTO sortyard.provider_config"
            " (workspace_id, stage, provider, model, effort, updated_by)"
            " VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (workspace_id, stage) DO UPDATE SET provider = excluded.provider,"
            "  model = excluded.model, effort = excluded.effort,"
            "  updated_by = excluded.updated_by, updated_at = clock_timestamp()"
            " RETURNING stage, provider, model, effort, updated_by, updated_at",
            (req.workspace_id, stage, provider, model, effort, Jsonb(req.actor)),
        ).fetchone()
    after = _provider_entry(stage, row)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "provider_config",
        stage,
        action="update",
        transition="update",
        before=_provider_value(before),
        after=_provider_value(after),
    )
    return Reply(200, after)


@handles("getItem")
def get_item(req: Request) -> Reply:
    """One item as it was admitted (enough to file it again elsewhere) and where it is now."""
    item_id = load_item(req)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        # Before migration 0021 an item has no pinned definitions to show.
        query = _ITEM.format(
            definitions="s.definitions" if pins_ready(req.conn) else "NULL::jsonb",
            inputs=latest_input("s", inputs_ready(req.conn)),
            scope=scope_of("s", scope_ready(req.conn)),
        )
        found = cursor.execute(query, (req.workspace_id, item_id)).fetchone()
    assert found is not None
    entered = found["entered_at"]
    pinned = None
    if pins_ready(req.conn):
        held = req.conn.execute(
            "SELECT table_record FROM sortyard.item_pin WHERE workspace_id = %s AND item_id = %s",
            (req.workspace_id, item_id),
        ).fetchone()
        pinned = held[0] if held is not None else None
    stop = stop_of(req.conn, req.workspace_id, found, pinned)
    # The current stay's detail is `redacted` as every item read serves it (audit S1); what a
    # person gave (title, spec, scope) has credential-shaped text masked, as the timeline's
    # amendment Events have. Need names (`secret:NAME`) are names, served as admitted.
    # `question` is read from the stored detail.
    return Reply(
        200,
        {
            **found,
            **{key: _masked(found[key]) for key in ("title", "spec", "scope") if key in found},
            "question": question_answers(pinned, found["detail"], found.get("spec")),
            "entered_at": entered.isoformat() if entered else None,
            "detail": redacted(_own_runs(found["detail"] or {}, req.actor)),
            "workflow_id": workflow_id(req.workspace_id, item_id),
            "stop": stop,
            "trace_id": item_trace_id(req.workspace_id, item_id),  # its spans' (I123, traces)
        },
    )


#: What a stop's fields may hold: a name (a state, a cause, an outcome, an answer, a need), never
#: free text, so nothing a person or a worker wrote reaches them.
STOP_WORD = re.compile(r"[a-z0-9][a-z0-9@_.:-]{0,63}")
#: The item's latest Events read to find what entered its current stay.
STOP_EVENTS = 50


def _doc(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _word(value: Any) -> str | None:
    """`value` when it is a name, and one the one redaction (S1) leaves as it is; else None."""
    if isinstance(value, str) and STOP_WORD.fullmatch(value) and _masked(value) == value:
        return value
    return None


def stop_of(conn: Conn, workspace: str, found: Mapping[str, Any], pinned: Any) -> Doc | None:
    """Why the item stopped, in plain fields (owner, I112 addendum), or None while it is not
    stopped. A stop is what the project's open asks list (`kernel.asks`): a stay a decision or
    a person owns (a decision, an escalation), a wait on model capacity the lane escalated, and
    an ended item whose Job cleanup was refused. Each serves the phase it stopped from, the
    workflow (the item workflow, the pinned state-table ref and its version) and what fired,
    read from the Events that entered the stay (its question, for an escalation): names only."""
    state, kind = found.get("state"), found.get("state_kind")
    rows = conn.execute(
        "SELECT doc FROM sortyard.event WHERE workspace_id = %s AND object_kind = 'item'"
        " AND object_id = %s ORDER BY seq DESC LIMIT %s",
        (workspace, found["id"], STOP_EVENTS),
    ).fetchall()
    events = [row[0] for row in rows if isinstance(row[0], dict)]
    entered = next(
        (
            e
            for e in events
            if (e.get("transition") or {}).get("to") == state
            and (e.get("transition") or {}).get("name") != "escalation"
        ),
        None,
    )
    escalations = [
        e.get("facts") or {}
        for e in events
        if (e.get("transition") or {}).get("name") == "escalation"
    ]
    detail = _doc(found.get("detail"))
    came = _doc(_doc(entered).get("transition")).get("from")
    fired: dict[str, Any] = {}
    phase = None
    if kind == "decision" or found.get("owner") == PERSON_OWNER:
        facts = _doc(_doc(entered).get("facts"))
        decision, request = _doc(facts.get("decision")), _doc(facts.get("request"))
        asked = _doc(detail.get("question")) or _doc(decision.get("question"))
        phase = _word(asked.get("state")) or _word(came)
        fired = {
            "cause": _word(asked.get("cause")) or _word(facts.get("cause")),
            "outcome": _word(asked.get("outcome")) or _word(facts.get("outcome")),
            "action": _word(asked.get("action")) or _word(facts.get("action")),
            "request": _word(request.get("answer")),
            "decision": _word(decision.get("answer")),
            "decided_by": _word(decision.get("source")),
            "need": _word(detail.get("need")),
        }
        # A held review of a fix's diff: what it recorded of the findings sent to the fix.
        held = _doc(_doc(asked.get("detail")).get("fix_diff")) or _doc(facts.get("fix_diff"))
        if held:
            fired["fix_diff"] = {
                "earlier": held.get("earlier") if type(held.get("earlier")) is int else None,
                **{
                    k: [n for n in held.get(k) or [] if type(n) is int]
                    for k in ("answered", "unanswered", "unknown")
                    if k != "unknown" or k in held
                },
            }
    elif (
        kind == "need"
        and detail.get("need") == CAPACITY_NEED
        and any(f.get("need") == CAPACITY_NEED for f in escalations)
    ):
        phase = _word(came)
        fired = {"cause": "model-capacity", "need": CAPACITY_NEED}
    elif kind == "terminal" and any("job_cleanup_refused" in f for f in escalations):
        phase = _word(state)
        fired = {"cause": "job-cleanup-refused"}
    else:
        return None
    ref = (found.get("definitions") or {}).get("state-table")
    version = pinned.get("version") if isinstance(pinned, dict) else None
    # The log of the dispatch the stop came from: its latest stay in the phase (I123).
    logged = None if phase is None else stay_log(conn, workspace, str(found["id"]), phase)
    return {
        "phase": phase,
        "log": None if logged is None else log_path(workspace, str(found["id"]), logged),
        "workflow": {
            "name": ITEM_WORKFLOW,
            "table": ref if isinstance(ref, dict) else None,
            "table_version": version if type(version) is int else None,
        },
        "fired": {key: value for key, value in fired.items() if value is not None},
    }


#: The input an answer brings with it (D3): change-spec the new spec, re-scope the new scope,
#: relink the new links. Each is written as a new input version (migration 0022).
ANSWER_INPUTS = {"change-spec": "spec", "re-scope": "scope", "relink": "blocked_by"}
#: What change-spec may bring in place of a whole spec: the new outcome alone. It is written into
#: the item's latest stored spec here, so every field the person did not edit stays as stored (a
#: reader is served the spec masked, and may not give back the design a workflow wrote).
OUTCOME = "outcome"
#: The stay the person answered, by its `entered_at` as getItem served it with the question.
VIEWED_STAY = "stay_entered_at"

_ASKED = (
    "SELECT i.title, i.state, i.state_kind, i.entered_at, r.detail, {table} AS table_record,"
    "       {policy} AS policy,"
    "       s.spec, s.item_id IS NOT NULL AS has_spec, i.project_id, s.lane, s.repository,"
    "       s.base, s.needs, i.risk_tier, i.milestone_id, i.sequence,"
    "       ARRAY(SELECT l.blocked_by FROM sortyard.item_link AS l"
    "         WHERE (l.workspace_id, l.item_id) = (i.workspace_id, i.id) ORDER BY 1) AS links"
    " FROM sortyard.item AS i"
    " LEFT JOIN sortyard.item_spec AS s ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
    " LEFT JOIN sortyard.item_run AS r"
    "   ON (r.workspace_id, r.item_id, r.sequence) = (i.workspace_id, i.id, i.sequence)"
    "{pin}"
    " WHERE i.workspace_id = %s AND i.id = %s"
)


def open_question(detail: Any) -> Doc | None:
    """The question a person must answer, as the escalation recorded it on the item's stay
    (the need "a different answer"), or None: no question is open."""
    if not isinstance(detail, dict) or detail.get("need") != NEED:
        return None
    question = detail.get("question")
    return question if isinstance(question, dict) else None


def item_answers(table_record: Any) -> Mapping[str, Any]:
    """The answers by cause the decision state of the item's pinned table lists (D3), with
    `direct` on an unagreed design stop pinned before it (`states.decision_answers`); empty for
    an item on a table that lists none, or with no pinned table."""
    if not isinstance(table_record, dict):
        return {}
    # Through the one place that also gives a design stop pinned before `direct` its answers.
    return states.decision_answers(states.from_record(table_record))


def noncode_fits(
    table_record: Any, spec: Any, fits: Sequence[str], detail: Any = None, at: Any = None
) -> tuple[str, ...]:
    """`fits` as a non-code item (sy-noncode-route, `states.noncode_active`: its marker and a
    validated non-code pin) is offered them: none that leads to a build, a check, a fix or a
    merge, `@asked` and `@origin` resolved to where the open question sends it (else the stay
    `at`, which a request interrupts), and none that writes its inputs; `fits` itself for any
    other item."""
    table = pinned_table(table_record)
    given = spec if isinstance(spec, Mapping) else None
    if table is not None and states.command_active(given, table):  # sy-command-runs
        return states.command_answers(table, tuple(fits), open_question(detail))
    if not states.noncode_active(given, table):
        return tuple(fits)
    question = open_question(detail)
    return states.noncode_answers(table, tuple(fits), question, at if isinstance(at, str) else None)


def question_answers(table_record: Any, detail: Any, spec: Any = None) -> Doc | None:
    """The item's open question as getItem lists it: its cause and the answers it takes (D3);
    None when its table lists none and offers it nothing (`policies.offered`: an
    unanswered-after-fix question takes recheck by the routes of its decision, whether or not
    the table lists answers)."""
    offered = item_answers(table_record)
    cause = policies.cause_of(open_question(detail))
    fits = policies.offered(offered, cause, pinned_table(table_record))
    if not offered and not fits:
        return None
    fits = noncode_fits(table_record, spec, fits, detail)
    return {"cause": cause, "answers": list(fits)}


def pinned_table(table_record: Any) -> StateTable | None:
    """The item's pinned table from its `table_record`; None with no pinned table."""
    return states.from_record(table_record) if isinstance(table_record, dict) else None


#: A fix's outcome when it says it cannot go on (table version 7 on): a decision.
STUCK = "stuck"


def closed_findings(
    conn: Conn, tenant: str, item: str, question: Doc, answer: str | None = None
) -> list[Doc]:
    """The findings an unresolved question leaves open: those its fix (the stay it came from)
    was handed and did not settle (`unresolved`, their places in that stay's findings), each
    with its place, its kind and that stay. Never a key or a text: what a reviewer wrote is not
    carried into what is served or published."""
    held = question.get("detail")
    detail: Doc = held if isinstance(held, dict) else {}
    rule = _held_rule(question, answer)
    if rule is not None:  # a held review of a fix's diff (or its scope growth): its findings
        return _held_review_findings(conn, tenant, item, detail, rule)
    places = [n for n in detail.get("unresolved") or [] if isinstance(n, int)]
    row = conn.execute(
        "SELECT detail, sequence FROM sortyard.item_run WHERE workspace_id = %s AND item_id = %s"
        " AND state = %s ORDER BY sequence DESC LIMIT 1",
        (tenant, item, question.get("state")),
    ).fetchone()
    stay = row[1] if row else None
    handed = row[0].get("findings") if row and isinstance(row[0], dict) else None
    handed = handed if isinstance(handed, list) else []
    found = []
    for n in places:
        finding = handed[n] if 0 <= n < len(handed) and isinstance(handed[n], dict) else {}
        kind = finding.get("kind")
        found.append({"index": n, "kind": kind if isinstance(kind, str) else None, "stay": stay})
        found[-1]["anchor"] = {k: finding[k] for k in ("repository", "file") if k in finding}
    return found


def _held_detail(question: Doc) -> bool:
    """Whether the question is a review of a fix's diff the rule fix-diff-review held."""
    return _held_rule(question) == policies.FIX_DIFF_RULE


def _held_rule(question: Doc, answer: str | None = None) -> str | None:
    """The rule a held review of a fix's diff was held under, when the question is one: the
    fix-diff-review rule, or the scope growth its approval did not accept, which only an
    accepting answer (`policies.SCOPE_ACCEPTING`: waive, accept-out-of-scope) closes
    (sy-scope-waive-carries-to-merge); a defer there closes nothing, as before. None
    otherwise."""
    detail = question.get("detail")
    rule = detail.get("rule") if isinstance(detail, dict) else None
    if rule == policies.SCOPE_GROWTH_RULE and answer not in policies.SCOPE_ACCEPTING:
        return None
    return rule if rule in policies.HELD_RULES else None


def _held_stay(
    conn: Conn, tenant: str, item: str, rule: str = policies.FIX_DIFF_RULE
) -> int | None:
    """The sequence of the item's last review held under `rule`: the decision stay the review
    went to."""
    row = conn.execute(
        "SELECT sequence FROM sortyard.item_run WHERE workspace_id = %s AND item_id = %s"
        " AND from_state = 'reviewing' AND detail->>'rule' = %s ORDER BY sequence DESC LIMIT 1",
        (tenant, item, rule),
    ).fetchone()
    return int(row[0]) if row else None


def _held_review_findings(
    conn: Conn, tenant: str, item: str, detail: Doc, rule: str = policies.FIX_DIFF_RULE
) -> list[Doc]:
    """The findings a review of a fix's diff held for a person (under `rule`), each with its
    place in the held review's findings, its kind and the stay that holds them (the decision
    the review went to): what a closing answer closes."""
    stay = _held_stay(conn, tenant, item, rule)
    held = detail.get("findings")
    found: list[Doc] = []
    for n, finding in enumerate(held if isinstance(held, list) else []):
        finding = finding if isinstance(finding, dict) else {}
        kind = finding.get("kind")
        found.append(
            {
                "index": n,
                "kind": kind if isinstance(kind, str) else None,
                "stay": stay,
                "anchor": {k: finding[k] for k in ("repository", "file") if k in finding},
            }
        )
    return found


def handed_findings(conn: Conn, tenant: str, item: str) -> list[Any]:
    """The findings the item's last stay with findings was handed (a fix's), as the item's
    workflow holds them to carry on with a person's words."""
    row = conn.execute(
        "SELECT detail->'findings' FROM sortyard.item_run WHERE workspace_id = %s AND item_id = %s"
        " AND jsonb_typeof(detail->'findings') = 'array' ORDER BY sequence DESC LIMIT 1",
        (tenant, item),
    ).fetchone()
    return list(row[0]) if row is not None and isinstance(row[0], list) else []


def _names_unresolved(question: Doc) -> bool:
    """Whether the question's fix gave a result naming the findings it left open."""
    detail = question.get("detail")
    return isinstance(detail, dict) and bool(detail.get("unresolved"))


def _ended_unanswered(question: Doc, cause: str, table: StateTable | None) -> bool:
    """Whether the question is of a fix's stay (one an executor works) that ended without saying
    which of its findings it left open: stuck, no usable result (its Job died, its limit passed,
    unrunnable), or any other end but an undeclared need's, which carries by its own rule."""
    if cause == STUCK:
        return True
    state = table.states.get(str(question.get("state"))) if table is not None else None
    return state is not None and state.owner == states.EXECUTOR_OWNER and cause != UNKNOWN_NEED


def handed_to(conn: Conn, tenant: str, item: str, question: Doc) -> list[Any]:
    """The findings the fix a question is of was handed: its own stay's (the item's last stay
    in the question's state), in their places; none when that stay was handed none."""
    row = conn.execute(
        "SELECT detail->'findings' FROM sortyard.item_run WHERE workspace_id = %s AND item_id = %s"
        " AND state = %s ORDER BY sequence DESC LIMIT 1",
        (tenant, item, question.get("state")),
    ).fetchone()
    return list(row[0]) if row is not None and isinstance(row[0], list) else []


def gravest(findings: Sequence[Doc]) -> str:
    """The gravest kind of `findings` as the decision policy matches it (`kind`)."""
    kinds = [f.get("kind") for f in findings]
    return next((kind for kind in policies.GRAVE if kind in kinds), policies.OTHER)


def admit_follow_up(
    req: Request, item_id: str, found: Mapping[str, Any], closes: list[Doc], reason: str
) -> str:
    """Admit the follow-up item a defer opens (D3): the deferred findings as its spec, the
    original's project, lane, repository, base, needs and risk tier, and a link to the original,
    which it waits for. Admitted like any item; the same defer again admits nothing new.

    The findings are carried by reference (the original item, its fix round's stay and their
    places there, with their blocking kinds), never by a reviewer's key or text: the follow-up's
    title, spec and pull request body are served and published, and what a reviewer wrote can
    repeat a credential a check printed (getItemFindings serves findings the same way)."""
    follow_up = f"{item_id}-defer-{found['sequence']}"
    original = found["spec"] if isinstance(found["spec"], dict) else {}
    tests = [
        a["test"]
        for a in original.get("acceptance") or []
        if isinstance(a, dict) and isinstance(a.get("test"), str)
    ]
    places = [f["index"] for f in closes]
    stay = closes[0].get("stay") if closes else None
    where = f"stay {stay} of {item_id}" if isinstance(stay, int) else item_id
    runner = original.get("runner")
    if not (isinstance(runner, str) and runner.strip()):
        runner = admission.PLATFORM_RUNNER
    spec: Doc = {
        # Admission refuses a spec with no runner (sy-admission-checks-warn): the follow-up
        # runs as its item did, a legacy item of none as the queue's own (platform).
        "runner": runner,
        "outcome": (
            f"The {len(closes)} review finding(s) deferred from {item_id} are fixed: the findings"
            f" at places {places} of the fix round of {where}, read with getItemFindings and"
            f" listItemRuns on {item_id}."
        ),
        "acceptance": [
            {"name": f"the deferred finding at place {n} of {item_id} is fixed"[:300],
             "test": tests[0]}
            for n in places
        ]
        if tests
        else [],
        "deferred": {
            "from": item_id,
            "stay": stay if isinstance(stay, int) else None,
            "reason": reason,
            "findings": [{"index": f["index"], "kind": f["kind"]} for f in closes],
        },
    }  # fmt: skip
    repository = found["repository"]
    needs = list(found["needs"] or [])  # as stored: admitting them again stores the same
    text = {
        "id": follow_up,
        "project_id": found["project_id"],
        "title": f"Deferred from {item_id}: {len(closes)} review finding(s)"[:200],
        "lane": found["lane"],
        "repository": repository,
        "base": found["base"],
        "risk_tier": found["risk_tier"],
        "milestone_id": found["milestone_id"],
        # As the item it follows carries it: a backlog entry's label is not looked up again.
        "milestone_label": True,
        "replaces": None,
    }
    in_project_scope(req.principal, found["project_id"])
    admit(req, text, {"needs": needs, "blocked_by": [item_id]}, spec)
    return follow_up


def _asked_row(req: Request, item_id: str) -> dict[str, Any]:
    """The item as a person's answer is checked against: its stay, pinned table and policy,
    admitted inputs and links. Not locked: the item's workflow writes its row, and the
    signal waits for the workflow."""
    pinned = pins_ready(req.conn)
    query = _ASKED.format(
        table="p.table_record" if pinned else "NULL::jsonb",
        policy="s.decision_policy" if pinned else "NULL::jsonb",
        pin=" LEFT JOIN sortyard.item_pin AS p"
        " ON (p.workspace_id, p.item_id) = (i.workspace_id, i.id)"
        if pinned
        else "",
    )
    with req.conn.cursor(row_factory=dict_row) as cursor:
        found = cursor.execute(query, (req.workspace_id, item_id)).fetchone()
    assert found is not None  # load_item found it
    return found


@handles("requestItemChange")
def request_item_change(req: Request) -> Reply:
    item_id = load_item(req)
    body = req.body
    inputs = (*ANSWER_INPUTS.values(), OUTCOME)
    known = {"answer", "reason", policies.FRESH, VIEWED_STAY, *inputs}
    if not isinstance(body, dict) or set(body) - known:
        raise unprocessable("the body is {answer, reason}, and the input an answer brings")
    answer, reason = body.get("answer"), body.get("reason")
    if not isinstance(answer, str) or not answer.strip():
        raise unprocessable("answer names the decision asked for")
    if (
        isinstance(reason, str)
        and answer in policies.DIRECTING
        and len(reason) > policies.DIRECTION_LIMIT
    ):
        # A person's direction reaches the agent whole or not at all: never cut without notice.
        # Checked before blank text, so an oversized reason is always told its length.
        raise unprocessable(
            f"reason is a direction of at most {policies.DIRECTION_LIMIT} characters;"
            f" {len(reason)} were received",
            "reason_too_long",
        )
    if not isinstance(reason, str) or not reason.strip():
        raise unprocessable("reason says why the change is asked for")
    if answer == policies.START_OVER:
        return start_over(req, item_id, body, reason)
    if req.signal_item is None:
        raise ApiError(
            503, "Service Unavailable", "this service runs without a workflow engine", "engine"
        )
    request_id = store.new_id("req")
    request: Doc = {"id": request_id, "answer": answer, "reason": reason}
    if answer == RECHECK:  # held to a new head since the last failed check (the workflow reads
        request[NEW_HEAD] = True  # the mark, so a recheck recorded before it replays as it ran)
    reply: Doc = {"id": request_id, "item_id": item_id, "answer": answer, "reason": reason}
    brought = {key: body[key] for key in inputs if key in body}
    if brought:
        _hold_stay(req, item_id, links="blocked_by" in brought)
    row = _asked_row(req, item_id)
    if VIEWED_STAY in body:
        # Before anything is checked, written or sent: an answer to a question the item has left
        # never reaches the stay it is in now, whatever that stay would take.
        _still_in(item_id, row, body[VIEWED_STAY])
        request["stay"] = row["sequence"]  # nor one it enters before the workflow hears of it
    offered_by = item_answers(row["table_record"])
    if not offered_by and brought:
        raise unprocessable("the body is {answer, reason}")
    if policies.FRESH in body:  # a command's restart without the results of the try before
        if type(body[policies.FRESH]) is not bool:
            raise unprocessable("fresh is true or false")
        if answer != policies.RESTART or not states.command(row["spec"]):
            raise unprocessable("only a restart of a command item takes fresh")
        if body[policies.FRESH]:
            request[policies.FRESH] = True
    # D3: the item's table lists the answers its questions take; and a recheck of a held review
    # is checked by where the decision it is put to sends it, whether the table lists any or not.
    if offered_by or asks_recheck(row, answer):
        request.update(
            answer_checked(req, item_id, row, offered_by, answer, reason, brought, request_id)
        )
        reply.update({k: request[k] for k in ("follow_up", "input_version") if k in request})
    elif answer in policies.CLOSING:
        # A closing answer on a table that lists none (an item admitted before them). Who may
        # close a security or data-loss finding is the item's pinned decision policy's (I156),
        # its rules for a person's answers, asked as for a checked request; one it grants is
        # sent marked checked, with what it closes (a held review too), so the workflow's
        # decision matches the same grant. A finding of kind other is sent as it always was, for
        # the pinned policy to decide: nothing else refuses on finding kind.
        # A policy pinned before its rules for a person's answers (none names `via`) has none
        # to ask: the shipped default's are asked, so an admin's is granted as it always was.
        # A waiver of a held review (a fix-diff hold, its report cut with no grave finding seen,
        # or a scope-growth hold: kind other) is asked and sent the same way, whatever its kind:
        # unchecked, it would carry no `closes_held`, the workflow could not match the grant
        # to the held head, and the item would come back to escalated (legacy-held-waiver-lost).
        closing, closes = closing_carried(req, item_id, row, answer)
        if closing["kind"] in policies.GRAVE or closing.get("closes_held") is not None:
            rules = (row["policy"] or {}).get("rules") or []
            asked = row if any("via" in rule for rule in rules) else {**row, "policy": None}
            granted_closing(req, item_id, asked, answer, reason, closing, closes)
            request.update(closing)
            reply.update({k: request[k] for k in ("follow_up",) if k in request})
    payload = {
        "kind": "request",
        # Who asked, with the role the token carries: the decision policy may grant by role.
        "request": {**request, "by": {**req.actor, "role": req.principal.role}},
    }
    signal_item = req.signal_item

    def send() -> None:
        try:
            signal_item(workflow_id(req.workspace_id, item_id), INPUT_SIGNAL, payload)
        except WorkflowNotFound:
            raise conflict(f"item {item_id!r} has no running workflow", "no_workflow") from None
        except (EngineUnavailable, TimeoutError):
            raise ApiError(
                503, "Service Unavailable", "the workflow engine did not answer", "engine"
            ) from None

    if "input_version" in request:
        # The input the answer brought is committed before the workflow hears of it: the work
        # it starts reads the item's latest committed inputs, which must be these. Sent again
        # after a failed signal, the same input writes nothing new.
        req.after_commit.append(send)
    else:
        send()
    # The request is an operator's act: it is in the audit log whether or not the workflow
    # grants it. What the workflow did with it is on the item's timeline.
    store.audit(
        req.conn,
        req.workspace_id,
        req.actor,
        "create",
        "item_request",
        request_id,
        None,
        {"item_id": item_id, "answer": answer},
        reason,
    )
    return Reply(202, reply)


def start_over(req: Request, item_id: str, body: Doc, reason: str) -> Reply:
    """File an item withdrawn with its fix rounds spent anew (sy-two-rounds-then-out): admitted as
    any item is, under a fresh id, on the base, with the spec the item had (or with the `outcome`
    or `spec` the person gives), and `replaces` as its one link to it. Nothing a review or a
    workflow wrote is read. Once: a second request is refused (409), and the retry of one whose
    answer was lost takes the id it reserved."""
    given = set(body) - {"answer", "reason", VIEWED_STAY}
    if given not in (set(), {"spec"}, {OUTCOME}):
        raise unprocessable("start-over brings a new spec, a new outcome, or neither", "input")
    if OUTCOME in body:
        non_empty_string(body, OUTCOME)
    elif "spec" in body and not isinstance(body["spec"], dict):
        raise unprocessable("spec must be an object", "input")
    tenant = req.workspace_id
    req.conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"start-over:{tenant}:{item_id}",)
    )
    row = _asked_row(req, item_id)
    in_project_scope(req.principal, row["project_id"])
    if row["state_kind"] != "terminal" or (row["detail"] or {}).get("rule") != FIX_ROUNDS_SPENT:
        raise unprocessable("only an item withdrawn with its fix rounds spent is started over")
    if VIEWED_STAY in body:
        _still_in(item_id, row, body[VIEWED_STAY])
    again = req.conn.execute(
        "SELECT item_id FROM sortyard.item_spec WHERE workspace_id = %s AND replaces = %s",
        (tenant, item_id),
    ).fetchone()
    if again is not None:
        # Not as what: a workspace-wide caller may have replaced it in another project.
        raise conflict(f"item {item_id!r} was started over already", "started_over")
    latest = (
        req.conn.execute(_INPUTS, (tenant, item_id)).fetchone() if inputs_ready(req.conn) else None
    )
    had = latest[1] if latest is not None else row["spec"]
    if "spec" in body:
        unmasked("spec", body["spec"], had)
    # `finding` is what reviews wrote (R7), on an item filed from findings: it stays behind, in a
    # spec the person gives too, which may be the old one read back.
    without = {"finding", *(() if "spec" in body else admission.RESERVED_KEYS)}
    spec = {k: v for k, v in body.get("spec", had).items() if k not in without}
    if OUTCOME in body:
        unmasked(OUTCOME, body[OUTCOME], had.get(OUTCOME))
        spec[OUTCOME] = body[OUTCOME]
    reserved: list[str] = []
    text = {
        **{k: row[k] for k in ("project_id", "title", "lane", "repository", "base", "risk_tier")},
        "id": admission.fresh_id(req.conn, tenant, item_id, reserved.append),
        "milestone_id": row["milestone_id"],
        "milestone_label": True,  # as the item carries it, not looked up again
        "replaces": item_id,
        "scope": latest[2] if latest is not None else admitted_scope(req.conn, tenant, item_id),
    }

    def reserve_fresh() -> None:
        for each in reserved:
            reserve_id(req, item_id, each)

    lists = {"needs": list(row["needs"] or []), "blocked_by": []}
    _, item = admit(req, text, lists, spec, before_start=reserve_fresh)
    request_id, answer = store.new_id("req"), policies.START_OVER
    said = {"item_id": item_id, "answer": answer}
    store.audit(
        req.conn, tenant, req.actor, "create", "item_request", request_id, None, said, reason
    )
    return Reply(202, {"id": request_id, **said, "reason": reason, "follow_up": item["id"]})


def _hold_stay(req: Request, item_id: str, *, links: bool) -> None:
    """Keep the item in the stay it is in until this request commits: an answer that writes an
    input is checked against the stay it writes it for. Its signal is sent after the commit, so
    the workflow is never waited on under this lock. Links' lock first, as every writer takes it."""
    if links:
        req.conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"item_link:{req.workspace_id}",)
        )
    req.conn.execute(
        "SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s FOR UPDATE",
        (req.workspace_id, item_id),
    )


def _still_in(item_id: str, row: Mapping[str, Any], viewed: Any) -> None:
    """409 `moved` unless the item is still in the stay that began at `viewed`."""
    try:
        at = datetime.fromisoformat(viewed) if isinstance(viewed, str) else None
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise unprocessable(f"{VIEWED_STAY} is the item's entered_at, as getItem gives it")
    if row["entered_at"] != at:
        raise conflict(f"item {item_id!r} has moved on since the question this answers", "moved")


def asks_recheck(row: Mapping[str, Any], answer: str) -> bool:
    """Whether a request is a recheck of an unanswered-after-fix question: one `answer_checked`
    checks (`policies.offered` offers it only when the decision the request is put to sends it
    to the checks and their green to a review) even on a table that lists no answers."""
    cause = policies.cause_of(open_question(row["detail"]))
    return answer == RECHECK and cause == policies.UNANSWERED_AFTER_FIX


def answer_checked(
    req: Request,
    item_id: str,
    row: Mapping[str, Any],
    offered_by: Mapping[str, Any],
    answer: str,
    reason: str,
    brought: Doc,
    request_id: str | None = None,
) -> Doc:
    """A person's answer to the item's question, checked before it is sent (D3): it must be one
    the question's cause lists (422), the decision policy must grant it to the sender's role
    (403, naming the role it takes), and the input it brings is written. What the request
    carries besides: the gravest kind of the findings it closes, the findings, the follow-up
    item a defer admitted, the input version a change wrote."""
    question = open_question(row["detail"])
    cause = policies.cause_of(question)
    fits = policies.offered(offered_by, cause, pinned_table(row["table_record"]))
    fits = noncode_fits(row["table_record"], row["spec"], fits, row["detail"], row["state"])
    if answer not in fits:
        raise ApiError(
            422,
            "Unprocessable Content",
            f"the answer {answer!r} does not fit the item's question (cause {cause}):"
            f" it takes one of {list(fits)}",
            "answer",
            {"cause": cause, "answers": list(fits)},
        )
    needed = ANSWER_INPUTS.get(answer)
    if needed == "spec" and OUTCOME in brought and "spec" not in brought:
        needed = OUTCOME
    if needed is not None and needed not in brought:
        raise unprocessable(f"the answer {answer} brings the item's new {needed}", "input")
    if set(brought) - {needed}:
        raise unprocessable(
            f"the answer {answer} brings no {sorted(set(brought) - {needed})}", "input"
        )
    # Bound to the stay whose question it was checked against (the item's workflow takes it
    # in that stay alone), and marked checked: the policy's rules for a person's answers match
    # only such a request.
    carried: Doc = {"stay": row["sequence"], "via": policies.CHECKED}
    closes: list[Doc] = []
    if answer in policies.CLOSING:
        closing, closes = closing_carried(req, item_id, row, answer)
        carried.update(closing)
    elif (
        answer in policies.DIRECTING
        and question is not None
        and cause == "unresolved"
        and _names_unresolved(question)
    ):
        # The findings left open go on with the person's words, never dropped: the fix answers
        # each again, and a security or data-loss one not settled comes back to a person.
        held = closed_findings(req.conn, req.workspace_id, item_id, question)
        if answer == "re-scope":  # a finding the new scope leaves out is not the fixer's (X1)
            scope = scopes.of(brought.get("scope"), row["repository"])
            held = [f for f in held if scopes.inside(scope, row["repository"], f["anchor"])]
        carried["carries"] = [f["index"] for f in held]
    elif answer == "direct" and question is not None and _held_detail(question):
        # A person's words for a review the fix-diff rule held go on with that review's held
        # findings (the lead, 12-08 12:20 PM ET): the workflow hands them to the fix whole,
        # which answers each by key. Marked on the request, so a request from before this was
        # read replays as it was (Temporal keeps the signal's input in the history).
        carried["carry_held"] = True
    elif (
        answer in policies.DIRECTING
        and question is not None
        and _ended_unanswered(question, cause, pinned_table(row["table_record"]))
    ):
        # A fix that ended stuck (it said it cannot go on), or with no result fixing can use (its
        # Job died, its limit passed, it could not run), names no finding it settled: every one
        # it was handed is open, and a person's words for it (continue, direct, ...) go on with
        # them, never instead of them (12-08: a continue on sy-two-party-audit-run-binding-2
        # handed the next fix only the words; 12-24: so did one after a dropped connection). A
        # re-scope keeps those inside its new scope (X1).
        # Only what that fix itself was handed (its own stay's findings): a fix handed none
        # (a re-scope left none in scope, say) carries none, never an older round's.
        handed = handed_to(req.conn, req.workspace_id, item_id, question)
        if answer == "re-scope":
            scope = scopes.of(brought.get("scope"), row["repository"])
            handed = [f if scopes.inside(scope, row["repository"], f) else None for f in handed]
        carried["carries"] = [n for n, f in enumerate(handed) if f is not None]
    elif answer == "re-scope" and question is not None and cause == UNKNOWN_NEED:
        # A need the lane file does not declare stopped the work (G3), perhaps a fix of a
        # review's findings: the fix the answer starts goes on with the findings that fix was
        # handed which the new scope keeps (X1), a security or data-loss one wherever it is.
        scope = scopes.of(brought.get("scope"), row["repository"])
        handed = handed_findings(req.conn, req.workspace_id, item_id)
        carried["carries"] = [
            n for n, f in enumerate(handed) if scopes.inside(scope, row["repository"], f)
        ]
    if answer in policies.CLOSING:
        granted_closing(req, item_id, row, answer, reason, carried, closes)
    else:
        policy_granted(req, item_id, row, answer, carried)
    if needed is not None:
        carried["input_version"] = answer_inputs(
            req, item_id, row, needed, brought, reason, request_id
        )
    return carried


def closing_carried(
    req: Request, item_id: str, row: Mapping[str, Any], answer: str
) -> tuple[Doc, list[Doc]]:
    """What a closing answer to the item's open question carries, checked (`via`) and bound to
    its stay: the gravest kind of the findings it would close, their places, and the held review
    it closes by its stay (a scope-growth hold's too); and those findings. No open question
    closes nothing."""
    question = open_question(row["detail"])
    carried: Doc = {"stay": row["sequence"], "via": policies.CHECKED}
    closes = (
        closed_findings(req.conn, req.workspace_id, item_id, question, answer) if question else []
    )
    carried["kind"] = gravest(closes)
    carried["closes"] = [f["index"] for f in closes]
    rule = _held_rule(question, answer) if question is not None else None
    if rule is not None:
        carried["closes_held"] = (
            closes[0]["stay"] if closes else _held_stay(req.conn, req.workspace_id, item_id, rule)
        )
    return carried, closes


def granted_closing(
    req: Request,
    item_id: str,
    row: Mapping[str, Any],
    answer: str,
    reason: str,
    carried: Doc,
    closes: list[Doc],
) -> None:
    """Ask the item's pinned decision policy for a checked closing answer (403 decision_policy
    when it does not grant it), then mark what a granted one carries: a granted waiver of a held
    review, by whatever role (I156), approves its head as an admin's does (GRANTED_HELD), and a
    defer admits its follow-up item. The one path every checked closing answer takes, whether
    or not the item's table lists answers."""
    policy_granted(req, item_id, row, answer, carried)
    if "closes_held" in carried:
        carried[GRANTED_HELD] = True
    if answer == "defer" and closes:
        carried["follow_up"] = admit_follow_up(req, item_id, row, closes, reason)


def policy_granted(
    req: Request, item_id: str, row: Mapping[str, Any], answer: str, carried: Mapping[str, Any]
) -> None:
    """Refuse (403 decision_policy) a request the item's pinned decision policy (the shipped
    one if it pinned none) does not grant the sender's role, naming the roles it would grant it.
    The one place requestItemChange asks the policy: a closing answer on a security or
    data-loss finding is refused here alone, with the body it always had (audit S4, I156)."""
    rules = row["policy"]
    policy = policies.from_record(rules) if rules else policies.shipped()
    asked = {
        "item": item_id,
        "tenant": req.workspace_id,
        "state": row["state"],
        "cause": "request",
        "outcome": None,
        "default": None,
        "action": None,
        "request": {"answer": answer, **carried},
        "detail": row["detail"] or {},
    }
    role = req.principal.role
    if policies.grants(policy, asked, answer, role):
        return
    roles = [r for r in policies.ROLES if policies.grants(policy, asked, answer, r)]
    takes = f"it takes the role {' or '.join(roles)}" if roles else "no role is granted it"
    kind = carried.get("kind")
    if answer in policies.CLOSING and kind in policies.GRAVE:
        detail = f"the answer {answer} would close a {kind} finding: {takes}"
        detail += f" (the role {role} may not close one)"
    else:
        detail = f"the decision policy does not grant the role {role} the answer {answer}: {takes}"
    raise ApiError(
        403,
        "Forbidden",
        detail,
        "decision_policy",
        {"answer": answer, "role": role, "roles": roles},
    )


def answer_inputs(
    req: Request,
    item_id: str,
    row: Mapping[str, Any],
    key: str,
    brought: Doc,
    reason: str,
    request_id: str | None = None,
) -> int:
    """Write the input a change-spec, re-scope or relink brings as the item's next input
    version (migration 0022, as amendItem writes one); the version. Its Event names the
    request it answers (`request_id`), so the request and its amendment count as one hand."""
    if not row["has_spec"]:
        raise conflict(f"item {item_id!r} was not admitted with a spec", "no_spec")
    if not inputs_ready(req.conn):
        raise ApiError(
            503,
            "Service Unavailable",
            "the database does not hold input versions yet (migration 0022)",
            "migration",
        )
    if key == "blocked_by":
        req.conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"item_link:{req.workspace_id}",)
        )
    if key == OUTCOME:
        outcome = brought[key]
        if not isinstance(outcome, str) or not outcome.strip():
            raise unprocessable("outcome is the item's new outcome, as text", "input")
        asked = {OUTCOME: outcome}
    else:
        asked = amended_inputs({key: brought[key]})
    version, _ = write_inputs(
        req,
        item_id,
        asked,
        reason,
        row["spec"],
        row["links"],
        transition="answer",
        request_id=request_id,
    )
    return version


# --- amending a queued item (SY-DEC-040 I117 amendment, P5; migration 0022) ---------------------
#
# An item that has not started work is amended in place: it keeps its id, its row and its place
# in the queue, and each amendment is a new input version (sortyard.item_input) beside the
# write-once item_spec, which stays version 1. A version holds every amendable input whole; the
# item's timeline gets one Event per amendment naming who changed what and the previous value.
# An item in work takes an amendment only as a decision answer (requestItemChange), never here.

#: The deployment setting that turns amending in place off (chart `items.amendInPlace`): set
#: false while a release that does not read input versions (before migration 0022's) is the
#: rollback target, since it would dispatch an amended item on its first spec.
AMEND_ENV = "SORTYARD_AMEND_IN_PLACE"
#: The inputs an amendment may change.
AMENDABLE = ("spec", "scope", "blocked_by", "priority")

_INPUTS = (
    "SELECT v.version, v.spec, v.scope, v.blocked_by, v.priority FROM sortyard.item_input AS v"
    " WHERE v.workspace_id = %s AND v.item_id = %s ORDER BY v.version DESC LIMIT 1"
)


def amended_inputs(body: Doc) -> Doc:
    """The inputs an amendItem body changes, each checked."""
    asked = {key: body[key] for key in AMENDABLE if key in body}
    if not asked:
        raise unprocessable(f"name at least one input to change: {list(AMENDABLE)}")
    if "spec" in asked:
        spec = asked["spec"]
        if not isinstance(spec, dict):
            raise unprocessable("spec must be an object")
        reasons = admission.spec_reasons(spec)
        if reasons:
            raise ApiError(
                422, "Unprocessable Content", "; ".join(reasons), "amendment", {"reasons": reasons}
            )
    if "scope" in asked and asked["scope"] is not None and (why := scopes.reasons(asked["scope"])):
        raise ApiError(  # its shape here; the lane's repositories where it is written
            422, "Unprocessable Content", "; ".join(why), "amendment", {"reasons": why}
        )
    if "priority" in asked:
        priority = asked["priority"]
        if priority is not None and (isinstance(priority, bool) or not isinstance(priority, int)):
            raise unprocessable("priority must be an integer or null")
        if priority is not None and not -(2**31) <= priority < 2**31:
            raise unprocessable("priority is out of range")
    if "blocked_by" in asked:
        links = asked["blocked_by"]
        if not isinstance(links, list):
            raise unprocessable("blocked_by must be a list of ids")
        for each in links:
            store.check_id(each, "blocked_by must be a list of ids")
        asked["blocked_by"] = sorted(set(links))
    return asked


def link_cycle(conn: Any, tenant: str, item: str, blocked_by: Iterable[str]) -> list[str] | None:
    """The cycle `item` blocked by `blocked_by` would close, as the ids along it from `item`
    back to `item`, or None. The caller holds the tenant's link lock."""
    edges: dict[str, set[str]] = {}
    rows = conn.execute(
        "SELECT item_id, blocked_by FROM sortyard.item_link"
        " WHERE workspace_id = %s AND item_id <> %s",
        (tenant, item),
    ).fetchall()
    for waiting, blocker in rows:
        edges.setdefault(waiting, set()).add(blocker)
    edges[item] = set(blocked_by)
    # Depth first without recursion, so a chain of any length is walked: each frame is a node
    # and the blockers of it still to try.
    path = [item]
    stack = [iter(sorted(edges.get(item, ())))]
    seen: set[str] = set()
    while stack:
        nxt = next(stack[-1], None)
        if nxt is None:
            stack.pop()
            path.pop()
            continue
        if nxt == item:
            return [*path, item]
        if nxt in seen:
            continue
        seen.add(nxt)
        path.append(nxt)
        stack.append(iter(sorted(edges.get(nxt, ()))))
    return None


def _json(value: Any) -> str:
    """`value` as canonical JSON text, the form two inputs are compared in."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


@handles("amendItem")
def amend_item(req: Request) -> Reply:
    item_id = load_item(req)
    body = object_body(req)
    closed(body, {*AMENDABLE, "reason"}, ("reason",))
    reason = non_empty_string(body, "reason")
    asked = amended_inputs(body)
    if os.environ.get(AMEND_ENV, "").strip().lower() in ("false", "0", "off", "no"):
        raise ApiError(
            503,
            "Service Unavailable",
            f"amending a queued item is off in this deployment ({AMEND_ENV}, chart "
            "items.amendInPlace): the release it can be rolled back to does not read input "
            "versions, and would dispatch the item on its first spec",
            "setting",
        )
    if not inputs_ready(req.conn):
        raise ApiError(
            503,
            "Service Unavailable",
            "the database does not hold input versions yet (migration 0022)",
            "migration",
        )
    tenant = req.workspace_id
    # The lock every link writer takes (Ledger.link, admission's replaces), then the item row,
    # which its workflow's record step updates: a start recorded first refuses the amendment, an
    # amendment committed first is what the start reads.
    req.conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"item_link:{tenant}",))
    # Then its lane's lock, which the scheduler holds from reading readiness (the links) to
    # granting the slot: a grant is either seen here (409) or made after this commits, on the
    # amended links. The lane is written once, at admission.
    lane = req.conn.execute(
        "SELECT lane FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
        (tenant, item_id),
    ).fetchone()
    if lane is not None:
        req.conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"lane:{lane[0]}",))
    item = req.conn.execute(
        "SELECT i.state, i.state_kind, s.spec, s.item_id IS NOT NULL,"
        "       EXISTS (SELECT 1 FROM sortyard.item_slot AS t"
        "               WHERE (t.workspace_id, t.item_id) = (i.workspace_id, i.id))"
        # A stay in work before (an escalation frees the slot and a recheck queues it again):
        # it has started work, so it is not amended here either. The planning stage (G3) is
        # not work started: it comes before the queue and holds no slot.
        "       OR EXISTS (SELECT 1 FROM sortyard.item_run AS r"
        "               WHERE (r.workspace_id, r.item_id) = (i.workspace_id, i.id)"
        "                 AND r.state_kind = 'work'"
        "                 AND r.owner IS DISTINCT FROM %s),"
        "       ARRAY(SELECT l.blocked_by FROM sortyard.item_link AS l"
        "         WHERE (l.workspace_id, l.item_id) = (i.workspace_id, i.id) ORDER BY 1)"
        " FROM sortyard.item AS i LEFT JOIN sortyard.item_spec AS s"
        "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
        " WHERE i.workspace_id = %s AND i.id = %s FOR UPDATE OF i",
        (states.PLANNER_OWNER, tenant, item_id),
    ).fetchone()
    assert item is not None
    state, kind, admitted_spec, has_spec, worked, links = item
    if (kind is not None and kind != "queue") or worked:
        raise conflict(
            f"item {item_id!r} is in work (state {state}): it is amended here only while it is"
            " queued; an amendment in flight is a decision answer, asked for with"
            " requestItemChange",
            "in_work",
        )
    if not has_spec:
        raise conflict(f"item {item_id!r} was not admitted with a spec", "no_spec")
    version, inputs = write_inputs(req, item_id, asked, reason, admitted_spec, links)
    return Reply(200, {"item_id": item_id, "version": version, "inputs": inputs})


def scope_in_lane(req: Request, item_id: str, scope: Any) -> None:
    """422 unless `scope` names only repositories of the item's lane (plan item X1), as
    admission checks it; a lane this deployment does not run allows the item's own alone."""
    found = req.conn.execute(
        "SELECT lane, repository FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
        (req.workspace_id, item_id),
    ).fetchone()
    lane = req.kernel.lanes.get(found[0]) if found is not None and req.kernel else None
    allowed = list(lane.repositories) if lane is not None else [found[1]] if found else []
    if why := scopes.reasons(scope, allowed):
        raise ApiError(422, "Unprocessable Content", "; ".join(why), "scope", {"reasons": why})


def admitted_scope(conn: Any, tenant: str, item: str) -> Doc | None:
    """The scope an item was admitted with (migration 0025), or None (its own repository)."""
    if not scope_ready(conn):
        return None
    row = conn.execute(
        "SELECT scope FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
        (tenant, item),
    ).fetchone()
    return None if row is None else row[0]


def _keeps_masks(given: Any, stored: Any) -> bool:
    """Whether every mask in `given` is the stored text's own: each string that holds one stands,
    unchanged, where the stored value has it. A key that holds one is never taken."""
    if isinstance(given, str):
        return redaction.MASK not in given or given == stored
    if isinstance(given, Mapping):
        had = stored if isinstance(stored, Mapping) else {}
        return all(
            redaction.MASK not in key and _keeps_masks(inner, had.get(key))
            for key, inner in given.items()
        )
    if isinstance(given, list):
        old = stored if isinstance(stored, list) else []
        return all(
            _keeps_masks(inner, old[n] if n < len(old) else None) for n, inner in enumerate(given)
        )
    return True


def unmasked(name: str, given: Any, stored: Any) -> None:
    """422 `masked` when `given` could write the mask a reader was served over a stored value it
    stands for. Where the stored input holds text every read masks, a mask in an edited text
    cannot be told from asterisks a person wrote, so it is refused, never counted or guessed."""
    if _masked(stored) != stored and not _keeps_masks(given, stored):
        raise unprocessable(
            f"the {name} holds text that is hidden from readers and shown as {redaction.MASK}:"
            f" write out what stands there, or leave it out, with no {redaction.MASK} in what"
            " you change",
            "masked",
        )


def write_inputs(
    req: Request,
    item_id: str,
    asked: Doc,
    reason: str,
    admitted_spec: Any,
    links: Sequence[str],
    transition: str = "amend",
    request_id: str | None = None,
) -> tuple[int, Doc]:
    """Write the item's inputs `asked` changes as a new input version (migration 0022), with its
    Event (`transition`) and the previous values; the version of now and the inputs. The same
    inputs again write nothing. The caller holds the tenant's link lock when links change.
    `asked` may give an `outcome` for the spec: the latest stored spec with that outcome."""
    tenant = req.workspace_id
    latest = req.conn.execute(_INPUTS, (tenant, item_id)).fetchone()
    version = latest[0] if latest is not None else 1
    previous: Doc = {
        "spec": latest[1] if latest is not None else admitted_spec,
        "scope": latest[2] if latest is not None else admitted_scope(req.conn, tenant, item_id),
        "blocked_by": sorted(links),
        "priority": latest[4] if latest is not None else None,
    }
    kept: Doc = {}  # what a workflow wrote into the spec, which no caller gives
    if OUTCOME in asked:
        stored = previous["spec"] if isinstance(previous["spec"], Mapping) else {}
        kept = {k: v for k, v in stored.items() if k in admission.RESERVED_KEYS}
        given = {k: v for k, v in stored.items() if k not in kept}
        asked = {**{k: v for k, v in asked.items() if k != OUTCOME},
                 "spec": {**given, OUTCOME: asked[OUTCOME]}}  # fmt: skip
        unmasked(OUTCOME, asked["spec"][OUTCOME], stored.get(OUTCOME))
    else:
        for key in ("spec", "scope"):
            if key in asked:
                unmasked(key, asked[key], previous[key])
    if asked.get("scope") is not None:
        scope_in_lane(req, item_id, asked["scope"])
    admitted = admitted_spec if isinstance(admitted_spec, Mapping) else {}
    # An item admitted as an ask is built only on a spec of record (SY-DEC-045): a person's spec
    # for it is held to the three checks the spec stage holds its own to.
    if (
        "spec" in asked
        and admitted.get("runner") == admission.ASK_RUNNER
        and (reasons := admission.spec_of_record_reasons(asked["spec"]))
    ):
        raise unprocessable(
            "an ask's spec must be a spec of record: " + "; ".join(reasons), "admission"
        )
    # A spec's design is the design workflow's alone (SY-DEC-046): a person's spec never gives one.
    if isinstance(asked.get("spec"), Mapping) and (
        reasons := admission.reserved_reasons(asked["spec"])
    ):
        raise unprocessable("; ".join(reasons), "admission")
    # A command item (sy-command-runs) runs what it was admitted with: its limit is its pinned
    # table's and its commit is recorded. Another command is another item.
    if isinstance(asked.get("spec"), Mapping) and (
        states.command(admitted) or states.command(asked["spec"])
    ):
        raise unprocessable(
            "command-fixed: a command's spec is given at admission only; withdraw the item and"
            " admit another",
            "admission",
        )
    # A non-code item (sy-noncode-route) keeps its marker, and holds no doctrine rule.
    if isinstance(asked.get("spec"), Mapping):
        marked = states.noncode(admitted)
        if marked != states.noncode(asked["spec"]):
            raise unprocessable(
                "noncode-marker-fixed: an item's workflow noncode is given at admission only",
                "admission",
            )
        if marked and (held := admission.declared_holds(asked["spec"])):
            raise unprocessable(
                f"noncode-holds: the spec holds doctrine rule {held[0]}; a non-code item holds"
                " none",
                "admission",
            )
    if kept:
        asked = {**asked, "spec": {**asked["spec"], **kept}}
    inputs = {**previous, **asked}
    changed = {key: {"from": previous[key], "to": inputs[key]} for key in AMENDABLE}
    # Compared as JSON, not as Python values: true is not 1, nor 1.0 the same text as 1.
    changed = {
        key: value for key, value in changed.items() if _json(value["from"]) != _json(value["to"])
    }
    if not changed:  # the same inputs again: nothing is written
        return version, previous
    if "blocked_by" in changed:
        new_links = inputs["blocked_by"]
        if item_id in new_links:
            loop = [item_id, item_id]
            raise ApiError(
                422,
                "Unprocessable Content",
                f"{item_id} cannot be blocked by itself: {' -> '.join(loop)}",
                "cycle",
                {"cycle": loop},
            )
        known = {
            row[0]
            for row in req.conn.execute(
                "SELECT id FROM sortyard.item WHERE workspace_id = %s AND id = ANY(%s)",
                (tenant, new_links),
            )
        }
        unknown = [link for link in new_links if link not in known]
        if unknown:
            reasons = [
                f"unknown-link: {link!r} is not an item of this workspace" for link in unknown
            ]
            raise ApiError(
                422, "Unprocessable Content", "; ".join(reasons), "amendment", {"reasons": reasons}
            )
        cycle = link_cycle(req.conn, tenant, item_id, new_links)
        if cycle is not None:
            raise ApiError(
                422,
                "Unprocessable Content",
                f"blocked_by {new_links} would make a cycle: {' -> '.join(cycle)}",
                "cycle",
                {"cycle": cycle},
            )
        admission.relink(req.conn, tenant, item_id, new_links)
    by = {**req.actor, "role": req.principal.role}
    req.conn.execute(
        "INSERT INTO sortyard.item_input (workspace_id, item_id, version, spec, scope, blocked_by,"
        " priority, amended_by, reason) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            tenant,
            item_id,
            version + 1,
            Jsonb(inputs["spec"]),
            Jsonb(inputs["scope"]) if inputs["scope"] is not None else None,
            inputs["blocked_by"],
            inputs["priority"],
            Jsonb(by),
            reason,
        ),
    )
    store.record(
        req.conn,
        tenant,
        req.actor,
        "item",
        item_id,
        action="update",
        transition=transition,
        before={"input_version": version, **previous},
        after={"input_version": version + 1, **inputs},
        reason=reason,
        facts={
            "version": version + 1,
            "previous_version": version,
            "changed": changed,
            "by": by,
            "reason": reason,
            # The request this input answers (a change-spec, re-scope or relink): one hand.
            **({"request_id": request_id} if request_id is not None else {}),
        },
    )
    return version + 1, inputs


_ADMIT_TEXT = ("id", "project_id", "title", "lane", "repository")
_ADMIT_OPTIONAL = {"risk_tier": "medium", "base": "main", "milestone_id": None, "replaces": None}
_ADMIT_LISTS = ("needs", "blocked_by")


#: Who files the review findings a merged item left open in its project's backlog
#: (sortyard.services.findings_filed), on its AuditLog entries and ledger Events.
FINDING_FILER = {"kind": "system", "id": "review-findings-filer"}
_FILED_ENTRY = (
    "SELECT b.project_id, b.state FROM sortyard.backlog_entry AS b"
    " JOIN sortyard.event AS e ON e.workspace_id = b.workspace_id"
    "   AND e.object_kind = 'backlog_entry' AND e.object_id = b.id AND e.transition = 'create'"
    "   AND e.doc->'actor' = %s"
    " WHERE b.workspace_id = %s AND b.id = %s LIMIT 1"
)


def claim_id(conn: Any, tenant: str, oid: str) -> None:
    """Hold the id `oid` until the transaction ends. The findings filer takes it before it
    checks and names an entry `oid`, admitItem before it checks and admits an item `oid`, so
    neither checks the id while the other is claiming it (sy-review-findings-filed)."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"id:{tenant}:{oid}",))


def not_a_filed_reference(req: Request, text: Doc, spec: Doc) -> None:
    """Refuse (422) an admitItem that takes the id of an entry the findings filer made, in any
    state (open, admitted or dropped) and any project, or whose spec names another project's
    item as the finding it came from: an item admitted from a filed finding is admitted from
    its entry, in its own project (POST /backlog/{id}/admit), and reads only its own project's
    findings. The id is claimed first, as the filer claims it, so a filing and this admission
    cannot both take it."""
    project = text["project_id"]
    claim_id(req.conn, req.workspace_id, text["id"])
    row = req.conn.execute(
        _FILED_ENTRY, (Jsonb(FINDING_FILER), req.workspace_id, text["id"])
    ).fetchone()
    if row is not None:
        raise unprocessable(
            "id is a filed review finding's backlog entry: admit it through its entry,"
            " in its own project"
        )
    finding = spec.get("finding")
    source = finding.get("item_id") if isinstance(finding, dict) else None
    if source is not None:
        found = req.conn.execute(
            "SELECT project_id FROM sortyard.item WHERE workspace_id = %s AND id = %s",
            (req.workspace_id, str(source)),
        ).fetchone()
        if found is None or found[0] != project:
            raise unprocessable("spec.finding names an item of another project, or none")


@handles("admitItem")
def admit_item(req: Request) -> Reply:
    text, lists, spec = admission_request(object_body(req))
    in_project_scope(req.principal, text["project_id"])
    not_a_filed_reference(req, text, spec)
    created, admitted = admit(req, text, lists, spec)
    return Reply(201 if created else 200, admitted)


#: The longest title an ad-hoc job takes from its prompt when the caller gives none.
_ADHOC_TITLE = 80


@handles("createAdhocJob")
def create_adhoc_job(req: Request) -> Reply:
    """A prompt admitted as a non-code item (sy-adhoc-job-endpoint): the spec is built here, on
    the lane's first repository and admitItem's default base, and admitted as admitItem's is,
    so its refusals (an unknown lane, a table with no non-code stage) are admission's own.

    The caller names no id, so a start whose answer was lost is recovered by posting the same
    request again: it takes the id that admission left unfinished (`unfinished_job`)."""
    body = object_body(req)
    closed(body, {"project_id", "lane", "prompt", "title"}, ["project_id", "lane", "prompt"])
    for key in body:  # every field is text that is looked up or stored
        storable_string(body, key)
    prompt = body["prompt"]
    if not prompt.strip():
        raise unprocessable("prompt must not be blank")
    first_line = prompt.strip().splitlines()[0]
    text: dict[str, Any] = {
        **_ADMIT_OPTIONAL,
        "id": store.new_id("adhoc"),
        "project_id": body["project_id"],
        "title": body.get("title", first_line[:_ADHOC_TITLE]),
        "lane": body["lane"],
    }
    in_project_scope(req.principal, text["project_id"])
    lane = kernel_lanes(req).get(text["lane"])
    # No lane, no repository: admission refuses it as unknown-lane before reading one.
    text["repository"] = next(iter(lane.repositories), "") if lane is not None else ""
    spec = {
        "outcome": prompt,
        "workflow": "noncode",
        "runner": admission.PLATFORM_RUNNER,
        "acceptance": [{"name": "a report that answers the prompt", "test": "artifact:report"}],
    }
    lists: dict[str, list[str]] = {key: [] for key in _ADMIT_LISTS}
    unfinished = unfinished_job(req, text, lists, spec)
    if unfinished is not None:
        text["id"] = unfinished
        if finished_meanwhile(req, unfinished):
            asked = admission_of(req, text, lists, spec, lane)
            return Reply(201, admitted_doc(asked))
    try:
        _, admitted = admit(req, text, lists, spec)
    except ApiError as refused:
        # A pin kept for the id outlives this refusal, and its workflow may have started: the
        # caller is told the id, which it did not choose.
        if refused.status in (409, 503) and pin_kept(req, text["id"]):
            refused.extra["item_id"] = text["id"]
            refused.detail += f"; {text['id']!r} may have started: " + (
                # Refused for as long as the markers differ: a new job is another request.
                "for a new job, post another prompt or title"
                if refused.reason_code == "different_markers"
                else "post the same request again"
            )
        raise
    return Reply(201, admitted)


def storable_string(body: Doc, key: str) -> str:
    """A non-empty string Postgres can look up and store: no NUL, and nothing UTF-8 cannot
    hold (a lone surrogate, which JSON's `\\ud800` escape decodes to)."""
    value = non_empty_string(body, key)
    try:
        value.encode()
    except UnicodeEncodeError:
        raise unprocessable(f"{key} is not valid Unicode (an unpaired surrogate)") from None
    if "\x00" in value:
        raise unprocessable(f"{key} must not hold a NUL character")
    return value


def pin_kept(req: Request, item: str) -> bool:
    """Whether an admission of `item` committed its pin, as it does before it sends a start."""
    return pins_ready(req.conn) and (
        req.conn.execute(
            "SELECT 1 FROM sortyard.item_pin WHERE workspace_id = %s AND item_id = %s",
            (req.workspace_id, item),
        ).fetchone()
        is not None
    )


def unfinished_job(
    req: Request, text: Mapping[str, Any], lists: Mapping[str, list[str]], spec: Doc
) -> str | None:
    """The id an earlier createAdhocJob of this same request left unfinished: its pin is kept
    and names this request (`request_digest`), and no item has the id. Admitted under it, the
    start the engine may have taken is recovered (`admit`), not made twice. None only when there
    is no such pin: while there is one, this request is a retry and never gets a fresh id.

    Of several, one that can be finished now comes first: started with this installation's
    workflow markers, and not held by another request (admission's lock, taken here until the
    transaction ends). With none free the first is still the answer: the caller waits for its
    lock (`finished_meanwhile`), then answers it as the other request committed it, or finishes
    it. One started with other markers is admission's to refuse (`conflicting`, 409
    different_markers)."""
    if req.kernel is None or not (pins_ready(req.conn) and pin_requests_ready(req.conn)):
        return None
    lane = req.kernel.lanes.get(text["lane"])
    markers = dict(req.kernel.markers())
    rows = req.conn.execute(
        "SELECT p.item_id, p.request, p.markers FROM sortyard.item_pin AS p"
        " WHERE p.workspace_id = %s AND starts_with(p.item_id, 'adhoc-') AND p.request IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM sortyard.item AS i"
        "  WHERE i.workspace_id = p.workspace_id AND i.id = p.item_id) ORDER BY p.item_id",
        (req.workspace_id,),
    ).fetchall()
    current: list[str] = []
    others: list[str] = []  # started with workflow markers this installation no longer gives
    for item, request, kept in rows:
        if request == request_digest(admission_of(req, {**text, "id": item}, lists, spec, lane)):
            (current if kept is None or dict(kept) == markers else others).append(str(item))
    for item in current:
        locked = req.conn.execute(  # admission's own lock (`pin_for`), without waiting
            "SELECT pg_try_advisory_xact_lock(hashtext(%s))", (f"admit:{req.workspace_id}:{item}",)
        ).fetchone()
        if locked is None or not locked[0]:
            continue
        # Read again under the lock: another request may have finished it meanwhile.
        finished = req.conn.execute(
            "SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s",
            (req.workspace_id, item),
        ).fetchone()
        if finished is None:
            return item
    return next(iter([*current, *others]), None)


def finished_meanwhile(req: Request, item: str) -> bool:
    """Whether another request committed the job `unfinished_job` gave, asked once this request
    holds admission's lock on its id (waited for here, kept until the transaction ends). Such a
    job is this request's answer as committed, never admitted again: admission would ask the
    engine to start it once more, or compare it with what the item has become since, and a
    refusal there would tell the caller to post again, when no pin is left to find: a second
    job."""
    req.conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"admit:{req.workspace_id}:{item}",)
    )
    known = "SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s"
    return req.conn.execute(known, (req.workspace_id, item)).fetchone() is not None


AdmissionRequest = tuple[dict[str, Any], dict[str, list[str]], Doc]


def admission_request(body: Doc) -> AdmissionRequest:
    """An admitItem body, checked: its text fields with their defaults, its lists, its spec."""
    closed(
        body,
        {*_ADMIT_TEXT, *_ADMIT_OPTIONAL, *_ADMIT_LISTS, "spec", "scope"},
        [*_ADMIT_TEXT, "spec"],
    )
    text: dict[str, Any] = {key: non_empty_string(body, key) for key in _ADMIT_TEXT}
    # The repositories (and paths) it may change (plan item X1); admission checks them against
    # the lane's. None: its own repository.
    text["scope"] = body.get("scope")
    if text["scope"] is not None and not isinstance(text["scope"], dict):
        raise unprocessable("scope must be an object or null")
    for key, default in _ADMIT_OPTIONAL.items():
        text[key] = body.get(key, default)
        if key == "base":  # admission judges it: a malformed base is its 422 (malformed-base)
            continue
        if text[key] is not None and not (isinstance(text[key], str) and text[key]):
            raise unprocessable(f"{key} must be a non-empty string")
    lists = {key: body.get(key, []) for key in _ADMIT_LISTS}
    for key, value in lists.items():
        if not isinstance(value, list) or not all(isinstance(each, str) for each in value):
            raise unprocessable(f"{key} must be a list of strings")
    if not isinstance(body["spec"], dict):
        raise unprocessable("spec must be an object")
    store.check_id(text["id"], "id is not a valid id")
    for each in lists["blocked_by"]:
        store.check_id(each, "blocked_by must be a list of ids")
    return text, lists, body["spec"]


_PIN = (
    "SELECT definitions, table_record, merged_states, decision_policy, {kept} FROM"
    " sortyard.item_pin WHERE workspace_id = %s AND item_id = %s"
)


def request_digest(asked: admission.Admission) -> str:
    """What an admission request asks for, as one digest: the pin kept before its start
    records it, and a retry that asks for anything else is refused (migration 0054)."""
    fields = dataclasses.asdict(asked)
    text = json.dumps(fields, sort_keys=True, separators=(",", ":"), default=list)
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Pending:
    """The pin an unfinished admission of an id left (no item yet), whose start the engine may
    have taken: the request digest and workflow markers it was kept for (None: kept before
    migration 0054, so nothing shows which request it was)."""

    request: str | None
    markers: Mapping[str, Any] | None


def pin_for(
    req: Request, asked: admission.Admission
) -> tuple[StateTable | None, admission.Pinned | None, bool, Pending | None]:
    """The table and definitions a new item is admitted under, whether they were resolved now
    (else read back from the pin an earlier admission of the id left), and that pin when its
    admission is unfinished (`Pending`).

    Its project's definitions, else the workspace's, else the defaults (SY-DEC-040); a lane's
    check-limit applies on top. A stored version is checked again, by the rules of now, and an
    item is refused rather than started on one that no longer passes. An id already admitted
    gets nothing: its item keeps what it was admitted with."""
    assert req.kernel is not None
    req.conn.execute(  # the lock admission takes: one admission of an id at a time
        "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"admit:{asked.tenant}:{asked.item}",)
    )
    known = "SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s"
    admitted = req.conn.execute(known, (asked.tenant, asked.item)).fetchone() is not None
    ready = pins_ready(req.conn)  # before migration 0021 nothing is pinned or read back
    kept = "request, markers" if ready and pin_requests_ready(req.conn) else "NULL, NULL"
    pin = _PIN.format(kept=kept)
    earlier = req.conn.execute(pin, (asked.tenant, asked.item)).fetchone() if ready else None
    if earlier is not None:
        refs, record, merged, rules, request, markers = earlier
        if not admitted:  # an admission whose start may have been taken: only the same request
            conflicting(req, asked, request, markers)
        pinned = admission.Pinned(refs, tuple(merged), rules)
        pending = None if admitted else Pending(request, None if markers is None else markers)
        return states.from_record(record), pinned, False, pending
    if admitted:  # admitted before items were pinned: it keeps the table it started on
        return None, None, False, None
    if not ready:  # before migration 0021: as the release before, the image's table
        return legacy_table(req, asked), None, False, None
    found = {
        kind: definitions.resolve(req.conn, req.workspace_id, kind, asked.project)
        for kind in definitions.PINNED
    }
    stale = [
        f"definition: {d.kind} {d.scope} version {d.version}: {error}"
        for d in found.values()
        if d.scope != "default"
        for error in definitions.check(d.kind, d.text, definitions.READ)[0]
    ]
    if stale:
        raise ApiError(
            422, "Unprocessable Content", "; ".join(stale), "admission", {"reasons": stale}
        )
    lane = req.kernel.lanes.get(asked.lane)  # the lane file: a dependency set's only source
    table = states.with_fix_rounds(definitions.table_of(found[definitions.STATE_TABLE]))
    table = checking_limit(req, asked, table, lane)
    table = states.with_command_limit(table, asked.spec)  # a command's own (sy-command-runs)
    pinned = admission.Pinned(
        {kind: definition.ref() for kind, definition in found.items()},
        tuple(merged_states(table)),
        dict(found[definitions.DECISION_POLICY].record),
    )
    return table, pinned, True, None


def conflicting(
    req: Request, asked: admission.Admission, request: str | None, markers: Any
) -> None:
    """Refuse, before anything is written, a retry of an admission whose pin (and perhaps
    started workflow) was kept for another request, or that the installation would start with
    other workflow markers: the engine's run is the first request's, and stays as it is. A pin
    kept before migration 0054 records neither and is not checked."""
    assert req.kernel is not None
    if request is not None and request != request_digest(asked):
        raise conflict(
            f"{asked.item!r} was asked for with other content and its workflow may have started:"
            " retry the same request, or admit under another id",
            "different_request",
        )
    if markers is not None and dict(markers) != dict(req.kernel.markers()):
        raise conflict(
            f"{asked.item!r} was started with workflow markers {dict(markers)!r}; this"
            f" installation now starts with {dict(req.kernel.markers())!r}",
            "different_markers",
        )


def legacy_table(req: Request, asked: admission.Admission) -> StateTable:
    """What an item starts on with nothing pinned, as before the registry: the image's table, a
    lane's check-limit applied (and the deployment's decision policy answers it)."""
    assert req.kernel is not None
    return checking_limit(req, asked, shipped(), req.kernel.lanes.get(asked.lane))


def checking_limit(
    req: Request, asked: admission.Admission, table: StateTable, lane: Lane | None
) -> StateTable:
    """`table` with the checks' limit an item is admitted with: the lane's check-limit when it
    sets one; else, on the states with a `running` ceiling, one worked out from how long the
    repository's checks took in their latest runs (sy-checking-limit-from-history, plan C2),
    between the table's limit and the ceiling; else the table's own."""
    if lane is not None and lane.check_limit is not None:
        return with_checking_limit(table, lane.check_limit)
    # A base admission refuses (not a branch name, or one the lane excludes) has no history to
    # read: admission answers 422 with its reasons, never the lookup an error (#229 review).
    if not branch_name(asked.base) or (
        lane is not None and lane.bases and asked.base not in lane.bases
    ):
        return table
    # Only the checks the base wants count: the lane's configured ones, else those the base
    # branch's latest heads ran (what the CI adapter kept, by base and head).
    repository = lane.repositories.get(asked.repository) if lane is not None else None
    names = repository.checks if repository is not None else None
    longest = longest_check(req.conn, asked.repository, asked.base, names)
    return with_history_limit(table, longest)


def keep_pin(
    req: Request, asked: admission.Admission, table: StateTable | None, pinned: Any
) -> None:
    """Commit what a new item was resolved to before its workflow is started, on a connection
    of its own: if the start is taken and the answer lost, the retry pins the same."""
    assert req.kernel is not None and table is not None and pinned is not None
    if req.kernel.connect is None:
        return
    with req.kernel.connect() as conn:
        requested = pin_requests_ready(conn)
        conn.execute(
            "INSERT INTO sortyard.item_pin (workspace_id, item_id, definitions, table_record,"
            " merged_states, decision_policy"
            + (", request, markers) VALUES (%s, %s, " if requested else ") VALUES (")
            + "%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (
                asked.tenant,
                asked.item,
                Jsonb(dict(pinned.definitions)),
                Jsonb(states.to_record(table)),
                list(pinned.merged_states),
                Jsonb(dict(pinned.decision_policy or {})),
                *([request_digest(asked), Jsonb(dict(req.kernel.markers()))] if requested else []),
            ),
        )


def keep_engine_pin(
    req: Request,
    asked: admission.Admission,
    table: StateTable,
    pinned: admission.Pinned,
    markers: Mapping[str, Any],
) -> None:
    """Correct, once, the pin kept for this id to the start the engine kept instead (one that
    landed before this admission's own and pinned nothing): the engine's run is the truth, so
    the pin names the table it runs on and the markers it was started with (migration 0054).
    Before 0054 the pin stays.

    Written in the item's own transaction, never committed ahead of it: if the item rolls back,
    so does the correction, and an identical retry finds the pin as its request kept it and
    reads the engine's run again (a correction committed alone would refuse that retry for
    markers the installation does not start with, and strand the run without an item)."""
    if not pin_requests_ready(req.conn):
        return
    req.conn.execute(
        "UPDATE sortyard.item_pin SET definitions = %s, table_record = %s,"
        " merged_states = %s, decision_policy = %s, markers = %s, legacy_start = true"
        " WHERE workspace_id = %s AND item_id = %s AND NOT legacy_start",
        (
            Jsonb(dict(pinned.definitions)),
            Jsonb(states.to_record(table)),
            list(pinned.merged_states),
            Jsonb(dict(pinned.decision_policy or {})),
            Jsonb(dict(markers)),
            asked.tenant,
            asked.item,
        ),
    )


def reserve(req: Request, asked: admission.Admission, pending: Pending) -> Pending:
    """Record, committed before any start is sent, that the pin an unfinished admission left
    without a request (kept before migration 0054, and whose start the engine shows it never
    took) is this request's: if this start is taken and its answer lost, the retry can show the
    run to be its own (`reconcile`). A request recorded meanwhile by another retry is compared
    as any (`conflicting`): one asking for something else is refused, nothing started. Before
    0054 nothing can be recorded, so nothing is started: 503, retried once it lands."""
    assert req.kernel is not None
    if not pin_requests_ready(req.conn):
        raise awaiting_requests(asked)
    if req.kernel.connect is None:  # nothing can be committed ahead of the start
        raise conflict(
            f"{asked.item!r} has a pin whose request was not recorded (before migration 0054),"
            " and it cannot be recorded before a start: admit under another id",
            "unverifiable_request",
        )
    with req.kernel.connect() as conn:
        conn.execute(
            "UPDATE sortyard.item_pin SET request = %s, markers = COALESCE(markers, %s)"
            " WHERE workspace_id = %s AND item_id = %s AND request IS NULL",
            (request_digest(asked), Jsonb(dict(req.kernel.markers())), asked.tenant, asked.item),
        )
        row = conn.execute(
            "SELECT request, markers FROM sortyard.item_pin"
            " WHERE workspace_id = %s AND item_id = %s",
            (asked.tenant, asked.item),
        ).fetchone()
    if row is None or row[0] is None:
        raise conflict(
            f"{asked.item!r}: its pin's request could not be recorded before a start",
            "unverifiable_request",
        )
    conflicting(req, asked, row[0], row[1])
    return Pending(row[0], row[1])


def awaiting_requests(asked: admission.Admission) -> ApiError:
    """The answer to an admission whose start could not be shown, after a lost reply, to be
    its own: the database cannot record the request a pin was kept for (before migration
    0054). Retryable: nothing is started or written, and the same request admits once it lands."""
    return ApiError(
        503,
        "Service Unavailable",
        f"{asked.item!r} is not started until the database records the request its pin is kept"
        " for (migration 0054): retry once it has run",
        "migration",
    )


def require_request(req: Request, asked: admission.Admission) -> None:
    """The one check before a new item's start is sent: the pin committed for its id (on a
    connection of its own, so it outlives a rolled-back item) records this request's digest.
    Then a start taken whose answer is lost is one the identical retry shows to be its own
    (`reconcile`), never a run no retry can admit. Before migration 0054 (or 0021) nothing
    records it, and nothing is started (`awaiting_requests`). A kernel that keeps no pins
    (`Kernel.connect` None, in-process only) commits nothing ahead of a start."""
    assert req.kernel is not None
    if req.kernel.connect is None:
        return
    if not (pins_ready(req.conn) and pin_requests_ready(req.conn)):
        raise awaiting_requests(asked)
    with req.kernel.connect() as conn:
        row = conn.execute(
            "SELECT request FROM sortyard.item_pin WHERE workspace_id = %s AND item_id = %s",
            (asked.tenant, asked.item),
        ).fetchone()
    if row is None or row[0] is None:
        raise awaiting_requests(asked)
    if row[0] != request_digest(asked):
        raise conflict(
            f"{asked.item!r} was asked for with other content and its workflow may have started:"
            " retry the same request, or admit under another id",
            "different_request",
        )


def admit_under(
    req: Request,
    asked: admission.Admission,
    table: StateTable | None,
    pinned: admission.Pinned | None,
) -> bool:
    """The kernel's admission, its refusals as the API answers them."""
    assert req.kernel is not None
    lanes: Mapping[str, Lane] = req.kernel.lanes
    try:
        return admission.admit(req.conn, lanes, asked, table, pinned)
    except admission.Different as different:
        raise conflict(str(different), "different_item") from None
    except admission.Refused as refused:
        raise ApiError(
            422,
            "Unprocessable Content",
            str(refused),
            "admission",
            {"reasons": refused.reasons},
        ) from None


def command_commit(req: Request, asked: admission.Admission) -> str | None:
    """The commit a command item is admitted at: what its ref names now, as the kernel service
    reads it. None for any other item. A ref that names no branch or commit is refused (422);
    one that cannot be read now is 503: the caller asks again, and nothing was admitted."""
    assert req.kernel is not None
    if not states.command(asked.spec):
        return None
    ref = admission.command_ref(asked.spec, asked.base)
    try:
        if req.kernel.resolve_ref is None or not inputs_ready(req.conn):  # 0022 records it
            raise EngineUnavailable("this service has no kernel to read the ref with")
        commit = req.kernel.resolve_ref(asked.repository, ref)
    except (EngineUnavailable, WorkflowFailed, TimeoutError):
        raise ApiError(
            503,
            "Service Unavailable",
            f"the commit of the command's ref {ref!r} could not be read; nothing was admitted",
            "engine",
        ) from None
    if commit is None:
        reason = f"unknown-ref: {ref!r} names no branch or commit of {asked.repository}"
        raise ApiError(
            422, "Unprocessable Content", reason, "admission", {"reasons": [reason]}
        ) from None
    return commit


def legacy_pinned() -> admission.Pinned:
    """What an item a start without a pin made runs on, as pinned: the image's definitions."""
    return admission.Pinned(
        {kind: definitions.default(kind).ref() for kind in definitions.PINNED},
        tuple(merged_states()),
        None,
    )


def engine_run(req: Request, asked: admission.Admission) -> Mapping[str, Any] | None:
    """The start the engine kept for this item (`Kernel.started`), or None when none was
    taken. An engine that does not answer is 503 with nothing written: the retry recovers the
    same pin and run, and allocates nothing else meanwhile."""
    assert req.kernel is not None and req.kernel.started is not None
    try:
        return req.kernel.started(req.workspace_id, asked.item)
    except (EngineUnavailable, TimeoutError):
        raise ApiError(
            503, "Service Unavailable", "the workflow engine did not answer", "engine"
        ) from None
    except ValueError as unreadable:
        raise conflict(f"{asked.item!r}: {unreadable}", "unreadable_start") from None


def unreadable_start(asked: admission.Admission) -> ApiError:
    """The answer to an admission whose start the engine refused as one it has already, when
    this installation cannot read that start back (`Kernel.started` None): the run may be a
    start that pinned nothing or another attempt's, on another table or with other markers, and
    only what the engine kept shows which. Nothing is written: no item on a table and markers
    the run may not have, and no pin corrected to a guess (an item committed on a guess is
    never corrected by a later retry). Admitted once the engine can be read back."""
    return conflict(
        f"{asked.item!r} has a workflow the engine started already, and this installation"
        " cannot read back what it was started with: it is not admitted on a guess; retry"
        " once the engine's starts can be read, or admit under another id",
        "unreadable_start",
    )


def reconcile(
    req: Request,
    asked: admission.Admission,
    run: Mapping[str, Any],
    table: StateTable | None,
    pinned: admission.Pinned | None,
    pending: Pending | None,
) -> bool:
    """Admit the item as the start the engine kept (`run`) has it, whoever sent that start:
    the item and its pin name the table the run runs on and the markers it was started with.
    Returns whether the item was created now. A run the pin cannot show to be this request's
    (a pin kept before migration 0054 records no request) is refused, nothing written."""
    assert req.kernel is not None
    if pending is not None and pending.request is None:
        raise conflict(
            f"{asked.item!r} has a workflow the engine started for an admission whose request"
            " was not recorded (before migration 0054): it cannot be shown to be this one;"
            " admit under another id",
            "unverifiable_request",
        )
    markers = dict(run["markers"])
    kept = pending.markers if pending is not None else req.kernel.markers()
    record = dict(run["table"])
    ours = table is not None and states.to_record(table) == record
    if ours and kept is not None and dict(kept) == markers:
        return True  # the run is this admission's own: admitted as pinned, nothing started
    # A start that pinned nothing (or with other markers) won: the engine's run is the truth.
    req.conn.execute("ROLLBACK TO SAVEPOINT admission")
    run_table = states.from_record(record)
    legacy = legacy_pinned()
    keeps = (
        pinned
        if ours and pinned is not None
        else admission.Pinned(legacy.definitions, tuple(merged_states(run_table)), None)
    )
    created = admit_under(req, asked, run_table, keeps)
    keep_engine_pin(req, asked, run_table, keeps, markers)
    return created


def taken_default(
    req: Request, asked: admission.Admission, spec: Doc
) -> tuple[admission.Admission, Mapping[str, Any] | None]:
    """`asked` as the start the engine confirms it took for this request, with that engine
    record; else `asked` as given and None. Only a spec naming no runner can differ: its
    unfinished admission pinned the lane's default of then, which may have moved since (its
    answer lost). That pin's request is matched against this one on each runner a lane runs
    here (and the shipped ones), and only one the engine confirms it started is taken."""
    assert req.kernel is not None
    if not isinstance(spec, Mapping) or admission.names_runner(spec) or req.kernel.started is None:
        return asked, None
    if not (pins_ready(req.conn) and pin_requests_ready(req.conn)):
        return asked, None
    row = req.conn.execute(
        "SELECT p.request FROM sortyard.item_pin AS p WHERE p.workspace_id = %s"
        " AND p.item_id = %s AND NOT EXISTS (SELECT 1 FROM sortyard.item AS i"
        " WHERE i.workspace_id = p.workspace_id AND i.id = p.item_id)",
        (asked.tenant, asked.item),
    ).fetchone()
    if row is None or row[0] is None or row[0] == request_digest(asked):
        return asked, None
    runners = {each for lane in req.kernel.lanes.values() for each in lane.runners}
    runners |= {admission.PLATFORM_RUNNER, admission.LOCAL_RUNNER, admission.ASK_RUNNER}
    for each in sorted(runners):
        then = dataclasses.replace(asked, spec={**spec, "runner": each})
        if request_digest(then) == row[0]:
            run = engine_run(req, then)
            return (then, run) if run is not None else (asked, None)
    return asked, None


def admission_of(
    req: Request,
    text: Mapping[str, Any],
    lists: Mapping[str, list[str]],
    spec: Doc,
    lane: Lane | None,
) -> admission.Admission:
    """What `admit` asks the kernel to admit, from a request's checked fields: the one place it
    is built, so its digest (`request_digest`) is the same wherever it is worked out."""
    return admission.Admission(
        tenant=req.workspace_id,
        item=text["id"],
        project=text["project_id"],
        title=text["title"],
        lane=text["lane"],
        repository=text["repository"],
        # A spec naming no runner is admitted on its lane's default (sy-runner-defaults-
        # from-lane): pinned, digested and stored naming it, the runner key the only one added.
        # Every other field is the caller's, kept as given; that the runner was defaulted is
        # an admission warning (the admit Event's), never a field of the spec.
        spec=admission.with_runner(spec, lane),
        base=text["base"],
        needs=tuple(lists["needs"]),
        blocked_by=tuple(lists["blocked_by"]),
        risk_tier=text["risk_tier"],
        milestone=text["milestone_id"],
        milestone_label=bool(text.get("milestone_label")),
        replaces=text["replaces"],
        scope=text.get("scope"),
    )


def admitted_doc(asked: admission.Admission) -> Doc:
    """An admitted item as admission answers it."""
    return {
        "id": asked.item,
        "project_id": asked.project,
        "lane": asked.lane,
        "repository": asked.repository,
        "base": asked.base,
        "needs": list(asked.needs),
        "blocked_by": sorted(set(asked.blocked_by)),
        "workflow_id": workflow_id(asked.tenant, asked.item),
    }


def admit(
    req: Request,
    text: Mapping[str, Any],
    lists: Mapping[str, list[str]],
    spec: Doc,
    runner: str | None = None,
    policy: Callable[[Doc], str | None] | None = None,
    before_start: Callable[[], None] | None = None,
) -> tuple[bool, Doc]:
    """Admit one item (admitItem, admitBacklogEntry): the kernel's check, the item's workflow
    started in the same transaction, and the audit entry. Returns (created, the item as admitted).
    The caller has checked the fields' types and the caller's project scope. `runner`, when
    given, is the runner the caller admits on: an item this admission would put on another (its
    lane's default differing from the caller's view of it) is refused before anything is
    written, so a caller that chose the entry by its runner never starts work it did not
    choose (the feeder, sy-runner-defaults-from-lane). `policy`, when given, is the lane's
    runner policy of now (admitBacklogEntry): why the spec's runner is not taken, or None. It
    judges only a new start, after the engine is read: a start the engine confirms it took for
    this request is reconciled with and committed from that record, never checked or started
    again; with none confirmed, a new item whose runner the policy refuses is refused 422
    (`unpickable_entry`), nothing started or committed, and an item admitted before is not
    started again. `before_start`, when given, commits what the caller must have kept before a
    start (admitBacklogEntry's reserved id): called, as the pin is kept, only once the start is
    decided, never for a refused admission."""
    if text["replaces"] is not None and req.principal.project_id is not None:
        # The items whose links the replacement moves must be in this token's project too.
        req.conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"item_link:{req.workspace_id}",)
        )
        outside = req.conn.execute(
            "SELECT l.item_id FROM sortyard.item_link AS l JOIN sortyard.item AS i"
            "   ON (i.workspace_id, i.id) = (l.workspace_id, l.item_id)"
            " WHERE l.workspace_id = %s AND l.blocked_by = %s AND i.project_id IS DISTINCT FROM %s"
            " ORDER BY 1",
            (req.workspace_id, text["replaces"], req.principal.project_id),
        ).fetchall()
        if outside:
            raise forbidden(
                f"this token is confined to project {req.principal.project_id!r}: replacing "
                f"{text['replaces']!r} would move the links of {len(outside)} item(s) outside it",
                "project_scope",
            )
    if req.kernel is None:
        raise ApiError(
            503, "Service Unavailable", "this service runs without a workflow kernel", "engine"
        )
    lane = req.kernel.lanes.get(text["lane"])

    # Every new start takes the runner the lane's policy of now gives (its default for a spec
    # naming none), and a caller's runner is checked against that before anything else. No
    # runner an earlier attempt pinned is followed: a pin for another request is refused
    # (`conflicting`), and a start the engine took is only reconciled with (`reconcile`).
    asked = admission_of(req, text, lists, spec, lane)
    # A spec naming no runner whose start the engine confirms it took on another default (the
    # lane's default moved since, its answer lost): reconciled as that start, from that one
    # engine record (`confirmed`), never checked against the runners of now or started again.
    asked, confirmed = taken_default(req, asked, spec)
    if runner is not None and confirmed is None:
        took = asked.spec.get("runner") if isinstance(asked.spec, Mapping) else None
        if took != runner:
            raise conflict(
                f"admitted here on runner {took!r}, not the {runner!r} asked for",
                "runner",
            )
    table, pinned, fresh, pending = pin_for(req, asked)
    # Pinned, an item is admitted under a savepoint: if its workflow turns out to have been
    # started already by an attempt that pinned nothing (before migration 0021, its answer
    # lost), the item is admitted again as that attempt started it.
    req.conn.execute("SAVEPOINT admission")
    created = admit_under(req, asked, table, pinned)
    # A command's commit (sy-command-runs), read once the spec has passed and before anything is
    # committed or started: a ref that names nothing, or cannot be read, admits nothing.
    commit = command_commit(req, asked) if created else None

    # Nothing is committed ahead of the item before the decision to start it is made: the
    # engine read, a confirmed start reconciled, the lane's runner policy of now applied. A
    # refused admission leaves no pin (and no reserved id) behind, so the same entry is
    # admitted later on a lane that takes it, never refused as a different request.
    def persist() -> None:
        """What a new start needs committed before it is sent: the id reserved for the entry
        (`before_start`) and the pin a lost answer's retry is matched against (`keep_pin`)."""
        if before_start is not None:
            before_start()
        if created and fresh:
            keep_pin(req, asked, table, pinned)

    # The pin an unfinished admission left: its start may have been taken and its answer lost.
    # What the engine kept is read first; a run it has is reconciled with, never started again.
    # A pin whose request was not recorded (before migration 0054) and whose run the engine
    # does not have is reserved for this request before a start is sent: every start sent is
    # one a retry can show to be its own.
    recovered = False
    if created and pending is not None:
        run = confirmed
        if run is None and req.kernel.started is not None:
            run = engine_run(req, asked)
        if run is not None:
            created = reconcile(req, asked, run, table, pinned, pending)
            recovered = True
    # Only now, with no start the engine confirms, is the lane's runner policy of now applied:
    # to the new start this admission would send. Before refusing, a start with no pin (one
    # that pinned nothing, its answer lost) is looked for too: one the engine has is reconciled.
    problem = policy(dict(asked.spec)) if policy is not None and not recovered else None
    if problem is not None and created:
        run = None
        if pending is None and req.kernel.started is not None:
            run = engine_run(req, asked)
        if run is None:
            raise unprocessable(problem, "unpickable_entry")  # nothing committed: no pin
        persist()  # the engine's start is this item's: its pin is kept, then corrected to it
        created = reconcile(req, asked, run, table, pinned, pending)
        recovered = True
    else:
        persist()
    if created and not recovered and pending is not None and pending.request is None:
        pending = reserve(req, asked, pending)
    # An identical retry of an item on a base its lane no longer takes is answered as admitted,
    # and starts nothing: a workflow that runs goes on, one that is gone is not started again
    # on an excluded base (#229 review). So too an item admitted before whose runner its lane
    # no longer runs: it is not started again on that runner.
    lane = req.kernel.lanes.get(asked.lane)
    excluded = lane is not None and bool(lane.bases) and asked.base not in lane.bases
    excluded = excluded or problem is not None
    # Inside the transaction: an engine that does not take the start leaves no item behind.
    try:
        # An item admitted before pins starts again (only if its workflow is gone) as it was.
        started_on = table if table is not None else shipped()
        if not recovered and created:
            require_request(req, asked)  # every new item's start: its request is committed
        if not recovered and (created or not excluded):
            req.kernel.start_item(req.workspace_id, asked.item, asked.risk_tier, started_on)
    except ValueError:  # started by an earlier admission of the same item
        if created and req.kernel.started is not None:  # the engine's run is the truth
            run = engine_run(req, asked)
            if run is None:  # refused as started, yet nothing is there: not answered
                raise ApiError(
                    503, "Service Unavailable", "the workflow engine did not answer", "engine"
                ) from None
            created = reconcile(req, asked, run, table, pinned, pending)
        elif created:  # a run this installation cannot read back: nothing is committed
            raise unreadable_start(asked) from None
    except (EngineUnavailable, TimeoutError):
        raise ApiError(
            503, "Service Unavailable", "the workflow engine did not answer", "engine"
        ) from None
    admitted = admitted_doc(asked)
    if created and commit is not None:  # with the item, in its transaction
        admission.record_command_commit(req.conn, asked, commit)
    if created:
        # Who admitted the item and for whom: the AuditLog entry and the ledger Event, with the
        # same two parties (SY-DEC-028 (4).4). Admitting is no hand (exit_report.hands_of).
        store.record(
            req.conn,
            req.workspace_id,
            req.actor,
            "item",
            asked.item,
            action="create",
            transition="admit",
            before=None,
            after=admitted,
            # What admission warns of, the runner it defaulted included (sy-admission-checks-
            # warn, sy-runner-defaults-from-lane): kept with the admission, not in the spec.
            facts={"warnings": warned}
            if (warned := admission.shown_warnings(spec, admitted=asked.spec))
            else None,
        )
    return created, admitted


# --- the backlog (SY-DEC-021) ----------------------------------------------------------------
#
# Work written down before it is admitted: created, ranked and read here, so a deployment needs
# no outside tracker (INTENTS I94). An entry's id is the id its item is admitted under
# (unless that id names an ended item: `admission.fresh_id`). Rank
# orders a project's open entries only; once admitted, links order the item (HARNESS-V3 section
# 3.2). Rank is a number per entry, written under the project's advisory lock: a new entry goes
# to the bottom, a move takes the midpoint of its new neighbours, and when two neighbours are too
# close for a midpoint the project's open entries are renumbered in their order first.

BACKLOG_STATES = ("open", "admitted", "dropped")
RANK_STEP = 1024.0
RANK_MIN_GAP = 1e-6
_BACKLOG_OPTIONAL = ("lane", "repository", "base", "risk_tier")
_BACKLOG_EDITABLE = {"title", "spec", "blocked_by", "needs", "milestone", *_BACKLOG_OPTIONAL}
#: A milestone is a label, a slug (sy-backlog-milestones; migration 0046).
MILESTONE_SLUG = re.compile(r"[a-z0-9-]{1,64}")


def is_milestone(value: object) -> bool:
    return isinstance(value, str) and MILESTONE_SLUG.fullmatch(value) is not None


#: An entry, and for an admitted one its item's id and current state (sortyard.item).
_BACKLOG_ROW = (
    "SELECT b.id, b.project_id, b.title, b.spec, b.lane, b.repository, b.base, b.risk_tier,"
    "       b.blocked_by, b.needs, b.milestone, b.rank, b.state, b.drop_reason, b.source,"
    "       b.created_at, b.updated_at,"
    "       CASE WHEN b.state = 'admitted' THEN a.item_id END AS item_id,"
    "       i.state AS item_state, i.state_kind AS item_state_kind,"
    "       s.spec AS admitted_spec"
    " FROM sortyard.backlog_entry AS b"
    # The item an admitted entry names: the one given (%s, the admission writing it now), else
    # the one its admit Event records (sy-feeder-admit-ended-id-under-new-id).
    " CROSS JOIN LATERAL (SELECT COALESCE(%s::text,"
    f" {admission.entry_item('b.workspace_id', 'b.id')}) AS item_id) AS a"
    " LEFT JOIN sortyard.item AS i"
    "   ON (i.workspace_id, i.id) = (b.workspace_id, a.item_id) AND b.state = 'admitted'"
    # An admitted entry's warnings are its item's, as admitted (its lane, its runner).
    " LEFT JOIN sortyard.item_spec AS s"
    "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
)


def backlog_fields(body: Doc) -> Doc:
    """The entry fields a create or update body sets, each checked."""
    fields: Doc = {}
    if "title" in body:
        fields["title"] = non_empty_string(body, "title")
    if "spec" in body:
        if not isinstance(body["spec"], dict):
            raise unprocessable("spec must be an object")
        fields["spec"] = body["spec"]
    for key in _BACKLOG_OPTIONAL:
        if key in body:
            value = body[key]
            if value is not None and not (isinstance(value, str) and value):
                raise unprocessable(f"{key} must be a non-empty string or null")
            fields[key] = value
    if "blocked_by" in body:
        value = body["blocked_by"]
        if not isinstance(value, list):
            raise unprocessable("blocked_by must be a list of ids")
        for each in value:
            store.check_id(each, "blocked_by must be a list of ids")
        fields["blocked_by"] = sorted(set(value))
    if "needs" in body:
        value = body["needs"]
        if not (isinstance(value, list) and all(isinstance(each, str) and each for each in value)):
            raise unprocessable("needs must be a list of non-empty strings")
        fields["needs"] = list(dict.fromkeys(value))  # as declared, without repeats
    if "milestone" in body:
        value = body["milestone"]
        if value is not None and not is_milestone(value):
            raise unprocessable(
                "milestone must be a slug (a-z, 0-9 and -, 1 to 64 characters) or null"
            )
        fields["milestone"] = value
    return fields


def backlog_lock(req: Request, project_id: str) -> None:
    """Serialise the writes that order one project's backlog."""
    req.conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"backlog:{req.workspace_id}:{project_id}",),
    )


def read_entry(
    req: Request, entry_id: str, *, lock: bool = False, admitted_as: str | None = None
) -> Doc | None:
    """The entry `entry_id`; `admitted_as`, the id of the item it is being admitted as, before
    the admit Event that records it is written."""
    query = _BACKLOG_ROW + " WHERE b.workspace_id = %s AND b.id = %s"
    query += " FOR UPDATE OF b" if lock else ""
    with req.conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(query, (admitted_as, req.workspace_id, entry_id)).fetchone()
    return None if row is None else entry_doc(row, kernel_lanes(req))


def kernel_lanes(req: Request) -> Mapping[str, Lane]:
    """The lanes this service admits on; none without a workflow kernel."""
    return req.kernel.lanes if req.kernel is not None else {}


def entry_doc(row: Mapping[str, Any], lanes: Mapping[str, Lane]) -> Doc:
    """An entry as the API answers it, with the warnings admission records for its spec
    (`admission.warnings`, sy-admission-checks-warn): never refusals. An admitted entry's are
    those of its item's spec as admitted (the lane and runner admission took, which the admit
    call may have overridden); an entry not admitted is warned of as it would be admitted on
    its own lane, a spec naming no runner on that lane's default (`admission.with_runner`)."""
    doc = {key: value for key, value in row.items() if key != "admitted_spec"}
    if row.get("admitted_spec") is not None:
        took = row["admitted_spec"]
    else:
        lane = lanes.get(row["lane"]) if row.get("lane") is not None else None
        took = admission.with_runner(row["spec"], lane)
    return {
        **doc,
        "warnings": admission.shown_warnings(row["spec"], admitted=took),
        "blocked_by": list(row["blocked_by"]),
        "needs": list(row["needs"]),
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }


def load_entry(req: Request, *, lock: bool = False) -> Doc:
    """The entry this request names, in the caller's scope; with `lock`, under its project's
    lock and its own row lock."""
    entry_id = req.params["backlog_entry_id"]
    entry = found(read_entry(req, entry_id), "backlog entry", entry_id)
    in_project_scope(req.principal, entry["project_id"])
    if lock:
        backlog_lock(req, entry["project_id"])
        entry = found(read_entry(req, entry_id, lock=True), "backlog entry", entry_id)
    return entry


def open_entry(entry: Doc, action: str) -> None:
    if entry["state"] != "open":
        raise conflict(f"only an open entry is {action} (entry is {entry['state']})", "state")


def rank_between(low: float | None, high: float | None) -> float | None:
    """A rank strictly between two neighbours (None: no neighbour on that side), or None when
    they are too close for one."""
    if low is None and high is None:
        return RANK_STEP
    if low is None:
        assert high is not None
        return high - RANK_STEP
    if high is None:
        return low + RANK_STEP
    middle = (low + high) / 2
    return middle if high - low >= RANK_MIN_GAP and low < middle < high else None


def place(
    req: Request, project_id: str, entry_id: str, where: tuple[str, str]
) -> tuple[float, int]:
    """The rank that puts `entry_id` at `where` among the project's other open entries
    (("to", "top"|"bottom") or ("before"|"after", anchor id)), and how many entries were
    renumbered to make room. The caller holds the project's lock."""
    rows = req.conn.execute(
        "SELECT id, rank FROM sortyard.backlog_entry WHERE workspace_id = %s AND project_id = %s"
        " AND state = 'open' AND id <> %s ORDER BY rank, id",
        (req.workspace_id, project_id, entry_id),
    ).fetchall()
    order: list[tuple[str, float]] = [(row[0], row[1]) for row in rows]
    how, anchor = where
    if how == "to":
        index = 0 if anchor == "top" else len(order)
    else:
        ids = [each for each, _ in order]
        if anchor not in ids:
            raise conflict(
                f"{anchor!r} is not another open entry of project {project_id!r}", "anchor"
            )
        index = ids.index(anchor) + (how == "after")
    renumbered = 0
    while True:
        low = order[index - 1][1] if index > 0 else None
        high = order[index][1] if index < len(order) else None
        rank = rank_between(low, high)
        if rank is not None:
            return rank, renumbered
        order = [(each, RANK_STEP * (n + 1)) for n, (each, _) in enumerate(order)]
        req.conn.execute(
            "UPDATE sortyard.backlog_entry AS b SET rank = v.rank"
            " FROM unnest(%s::text[], %s::float8[]) AS v (id, rank)"
            " WHERE b.workspace_id = %s AND b.id = v.id",
            ([each for each, _ in order], [rank for _, rank in order], req.workspace_id),
        )
        renumbered = len(order)


def save_entry(
    req: Request,
    before: Doc,
    changes: Doc,
    transition: str,
    *,
    admitted_as: str | None = None,
    **record: Any,
) -> Doc:
    """Write `changes` to an entry and record the write; returns the entry as stored, naming
    `admitted_as` as its item when given (an admission, whose Event is written after the read)."""
    assignments = sql.SQL(", ").join(
        sql.SQL("{} = %s").format(sql.Identifier(key)) for key in changes
    )
    values = [Jsonb(value) if key == "spec" else value for key, value in changes.items()]
    req.conn.execute(
        sql.SQL(
            "UPDATE sortyard.backlog_entry SET {}, updated_at = now()"
            " WHERE workspace_id = %s AND id = %s"
        ).format(assignments),
        [*values, req.workspace_id, before["id"]],
    )
    read = read_entry(req, before["id"], admitted_as=admitted_as)
    after = found(read, "backlog entry", before["id"])
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "backlog_entry",
        before["id"],
        action="update",
        transition=transition,
        before=before,
        after=after,
        **record,
    )
    return after


@handles("listBacklog")
def list_backlog(req: Request) -> Reply:
    """A project's entries a page at a time: the open ones first, in rank order, then the
    others (admitted, dropped) by their last rank; filtered by milestone, all in rank order."""
    project_id = req.params["project_id"]
    in_project_scope(req.principal, project_id)
    # A filter given empty is malformed, never taken for an omitted one (the whole backlog).
    for name in ("state", "milestone"):
        if name in req.blank:
            raise store.bad_request(f"{name} may not be empty")
    state = req.query.get("state")
    if state is not None and state not in BACKLOG_STATES:
        raise store.bad_request(f"unknown state {state!r}")
    milestone = req.query.get("milestone")
    if milestone is not None and not is_milestone(milestone):
        raise store.bad_request("milestone must be a slug (a-z, 0-9 and -, 1 to 64 characters)")
    paging = store.Page.parse(req.query)
    # A milestone's entries are listed in rank order whatever their state; without one, the
    # open entries come first as before.
    order = "b.rank, b.id" if milestone is not None else "b.state <> 'open', b.rank, b.id"
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            _BACKLOG_ROW + " WHERE b.workspace_id = %s AND b.project_id = %s"
            " AND (%s::text IS NULL OR b.state = %s::text)"
            " AND (%s::text IS NULL OR b.milestone = %s::text)"
            f" ORDER BY {order} LIMIT %s OFFSET %s",
            (
                None,
                req.workspace_id,
                project_id,
                state,
                state,
                milestone,
                milestone,
                paging.limit + 1,
                paging.offset,
            ),
        ).fetchall()
    lanes = kernel_lanes(req)
    items = [entry_doc(row, lanes) for row in rows[: paging.limit]]
    more = len(rows) > paging.limit
    return Reply(200, {"items": items, "next_cursor": paging.cursor_after(len(items), more)})


# --- what the backlog takes (sy-backlog-refuses-unpickable; lead decision 2026-12-19, I140) -----
#
# An entry the backlog accepts must be one some lane can take, or the answer says why not: a
# create or update whose entry names a lane that runs no runner matching its spec.runner is
# refused with 422 and a reason naming the field (none given is not: it is admitted on the lane's
# default runner, sy-runner-defaults-from-lane), unless the entry is parked
# (its spec says `parked`, or the findings filer's `held`: true or a reason). An entry's read
# says whether it is admittable now and, when not, why (runner, blocked_by, refusal, ...).
# Entries written before are not changed: `sortyard-backlog unpickable` lists the open ones
# with no runner.

#: How long a refused admission stands for an entry that has not changed (`sortyard-feeder`).
REFUSAL_STANDS = timedelta(hours=6)


def standing_refusal(reason: str, spec: str) -> str:
    """SQL true when a recorded refusal's `reason` (its kinds as `kind: …`, joined by `; `)
    still refuses the entry whose spec is the jsonb `spec`: it names no kind, or one admission
    still refuses of that spec. A refusal for kinds that now only warn (`admission.WARNING_KINDS`,
    sy-admission-checks-warn) no longer stands, nor one for a spec check
    (`admission.admission_spec_reasons`) the spec now passes: an acceptance list refused before
    the change for a missing display name names a test file, which only warns now. So an entry
    refused for them alone before the change is taken again at once."""
    kinds = f"regexp_matches({reason}, '(?:^|; )([a-z][a-z-]*):', 'g')"
    warned = ", ".join(f"'{kind}'" for kind in admission.WARNING_KINDS)
    nonblank = "~ '[^[:space:]]'"
    tests = (
        f"CASE WHEN jsonb_typeof({spec} -> 'acceptance') = 'array'"
        f" THEN {spec} -> 'acceptance' ELSE '[]'::jsonb END"
    )
    named_test = (  # admission._test_path, as SQL: an acceptance entry with a nonblank test
        f"EXISTS (SELECT 1 FROM jsonb_array_elements({tests}) AS t(v)"
        f" WHERE jsonb_typeof(v -> 'test') = 'string' AND (v ->> 'test') {nonblank})"
    )
    runner = f"(jsonb_typeof({spec} -> 'runner') = 'string' AND ({spec} ->> 'runner') {nonblank})"
    ask = f"({spec} ->> 'runner') = '{admission.ASK_RUNNER}'"  # an ask names no test (ask_reasons)
    passed = (
        f"(m[1] = 'no-acceptance-test' AND COALESCE({ask} OR {named_test}, false))"
        f" OR (m[1] = 'no-runner' AND COALESCE({runner}, false))"
    )
    return (
        f"(NOT EXISTS (SELECT 1 FROM {kinds} AS k(m))"
        f" OR EXISTS (SELECT 1 FROM {kinds} AS k(m)"
        f" WHERE m[1] NOT IN ({warned}) AND NOT ({passed})))"
    )


def lane_runners(req: Request, lane: str | None) -> tuple[str, ...]:
    """The runners whose entries `lane` takes: its capability file's `runners` (the feeder takes
    no other: `sortyard.services.feeder.fed_runners`); none for a lane this deployment has no
    file for; for no lane named, those some lane here runs (any known one where none is here)."""
    lanes: Mapping[str, Lane] = req.kernel.lanes if req.kernel is not None else {}
    if lane is not None:
        found_lane = lanes.get(lane)
        return found_lane.runners if found_lane is not None else ()
    run = {runner for each in lanes.values() for runner in each.runners}
    # A service with no lane files (no kernel): the lane is given at admission, elsewhere.
    run = run or set(capabilities.KNOWN_RUNNERS)
    return tuple(runner for runner in capabilities.KNOWN_RUNNERS if runner in run)


#: The spec fields that park an entry: `parked` (a person's), `held` (the findings filer's: an
#: entry a person takes, filed with no runner: `sortyard.services.findings_filed`). Either
#: parks it when it is true or a reason with something other than white space in it.
PARKING = ("parked", "held")
_REASON = re.compile(r"\S")


def parked_by(spec: Mapping[str, Any]) -> str | None:
    """The field that parks the entry (true or a reason), or None."""
    for key in PARKING:
        value = spec.get(key)
        if value is True or (isinstance(value, str) and _REASON.search(value)):
            return key
    return None


def parked(spec: Mapping[str, Any]) -> bool:
    return parked_by(spec) is not None


def parked_sql(spec: str) -> str:
    """`parked` as SQL over the jsonb column `spec` (the feeder's candidates)."""
    each = (
        f"(({spec} -> '{key}') = 'true'::jsonb OR (jsonb_typeof({spec} -> '{key}') = 'string'"
        f" AND ({spec} ->> '{key}') ~ '[^[:space:]]'))"
        for key in PARKING
    )
    return "COALESCE(" + " OR ".join(each) + ", false)"  # a key not there: NULL, not parked


def runner_problem(req: Request, entry: Mapping[str, Any]) -> str | None:
    """Why no lane takes the entry's runner (the field named first), or None."""
    spec = entry.get("spec") or {}
    runner = spec.get("runner")
    lane = entry.get("lane")
    runners = lane_runners(req, lane)
    if lane is not None and not runners:
        return f"spec.runner cannot be taken: lane {lane!r} has no capability file here"
    where = "this lane runs" if lane is not None else "a lane runs one of"
    if not admission.names_runner(spec):
        # None given: admitted on the admitting lane's default runner, the first it runs
        # (sy-runner-defaults-from-lane), with a no-runner warning, never refused.
        return None
    if runner not in runners:
        return f"spec.runner {runner!r} is not run here; {where} {', '.join(runners)}"
    return None


def unpickable(req: Request, entry: Mapping[str, Any]) -> str | None:
    """Why no lane takes `entry` (its runner), or None: always None when it is parked."""
    if parked(entry.get("spec") or {}):
        return None
    return runner_problem(req, entry)


def refuse_unpickable(req: Request, entry: Mapping[str, Any]) -> None:
    """422 for an entry no lane takes (its runner), unless it is parked."""
    problem = unpickable(req, entry)
    if problem is not None:
        raise unprocessable(problem, "unpickable_entry")


def admittability(req: Request, entry: Doc) -> Doc:
    """`entry` with `admittable` and, when false, `admittable_reasons` ({reason, detail}
    each): its state, parked, its runner (or its lane), its unmerged blockers, a standing
    refusal. Whether the feeder admits it: the feeder's own conditions
    (`sortyard.services.feeder._ready`). A blocker outside a project-confined caller's project
    is never looked at: its state is not the caller's to read (as an item read is not)."""
    reasons: list[Doc] = []
    if entry["state"] != "open":
        reasons.append({"reason": "state", "detail": f"the entry is {entry['state']}"})
    parking = parked_by(entry["spec"])
    if parking is not None:
        reasons.append({"reason": "parked", "detail": f"{parking}: {entry['spec'][parking]}"})
    problem = runner_problem(req, entry)
    # Its runner as admitted on its lane: the one named, else the lane's default.
    lane = kernel_lanes(req).get(entry["lane"]) if entry["lane"] is not None else None
    runner = admission.entry_runner(entry["spec"], lane)
    if problem is not None:
        reasons.append({"reason": "runner", "detail": problem})
    elif runner is not None and runner not in admission.FED_RUNNERS:
        reasons.append(
            {
                "reason": "runner",
                "detail": f"spec.runner {runner!r} is admitted by a person, never by the feeder",
            }
        )
    if entry["lane"] is None:
        reasons.append({"reason": "lane", "detail": "no lane named: the feeder feeds by lane"})
    if entry["state"] == "open" and entry["blocked_by"]:
        pinned = pins_ready(req.conn)
        merged = "COALESCE(bs.merged_states, %s)" if pinned else "%s"
        spec_join = (
            " LEFT JOIN sortyard.item_spec AS bs"
            " ON (bs.workspace_id, bs.item_id) = (i.workspace_id, i.id)"
            if pinned
            else ""
        )
        confined = req.principal.project_id
        # For a confined caller, a blocker is merged only by an item in its own project: one
        # elsewhere reads the same whether it merged, did not, or is not there at all.
        rows = req.conn.execute(
            "SELECT blocker.id FROM unnest(%s::text[]) AS blocker(id)"
            " WHERE NOT EXISTS (SELECT 1 FROM sortyard.item AS i" + spec_join + ""
            " WHERE i.workspace_id = %s"
            f" AND i.id = {admission.entry_item('%s', 'blocker.id')}"
            " AND (%s::text IS NULL OR i.project_id = %s::text)"
            f" AND i.state = ANY({merged})) ORDER BY blocker.id",
            (
                entry["blocked_by"],
                req.workspace_id,
                req.workspace_id,
                confined,
                confined,
                merged_states(),
            ),
        ).fetchall()
        if rows:
            waiting = ", ".join(row[0] for row in rows)
            where = (
                f" (or outside project {confined!r}, not shown to this token)" if confined else ""
            )
            reasons.append({"reason": "blocked_by", "detail": f"not merged yet{where}: {waiting}"})
    if entry["state"] == "open":
        row = req.conn.execute(
            "SELECT r.status, r.reason FROM sortyard.backlog_admit_refusal AS r"
            " JOIN sortyard.backlog_entry AS e"
            "   ON (e.workspace_id, e.id) = (r.workspace_id, r.entry_id)"
            " WHERE r.workspace_id = %s AND r.entry_id = %s AND r.entry_updated_at = %s"
            " AND r.refused_at >= now() - %s AND " + standing_refusal("r.reason", "e.spec"),
            (req.workspace_id, entry["id"], entry["updated_at"], REFUSAL_STANDS),
        ).fetchone()
        if row is not None:
            reasons.append({"reason": "refusal", "detail": f"refused ({row[0]}): {row[1]}"})
    return {
        **entry,
        "admittable": not reasons,
        **({"admittable_reasons": reasons} if reasons else {}),
    }


@handles("getBacklogEntry")
def get_backlog_entry(req: Request) -> Reply:
    return Reply(200, admittability(req, load_entry(req)))


@handles("createBacklogEntry")
def create_backlog_entry(req: Request) -> Reply:
    body = object_body(req)
    required = ["id", "project_id", "title", "spec"]
    closed(body, {"id", "project_id", "source", *_BACKLOG_EDITABLE}, required)
    entry_id = non_empty_string(body, "id")
    store.check_id(entry_id, "id is not a valid item id")
    if not admission.ref_safe(entry_id):
        raise unprocessable("id is not a valid item id")
    project_id = non_empty_string(body, "project_id")
    asked: Doc = {
        "project_id": project_id,
        "source": non_empty_string(body, "source") if "source" in body else "native",
        "blocked_by": [],
        **dict.fromkeys(_BACKLOG_OPTIONAL),
        **backlog_fields(body),
    }
    if entry_id in asked["blocked_by"]:
        raise unprocessable("an entry is not blocked by itself")
    if req.principal.role == "grooming-agent" and req.principal.project_id is None:
        raise forbidden(
            "a grooming agent creates entries in its own project: this token names none",
            "project_scope",
        )
    in_project_scope(req.principal, project_id)
    needs = asked.pop("needs", [])
    milestone = asked.pop("milestone", None)
    # Needs and a milestone are hashed only when there are some, so a create from before
    # entries kept them (the same body, none) still compares equal to the entry it made.
    created_hash = store.content_hash(
        {
            "id": entry_id,
            **asked,
            **({"needs": needs} if needs else {}),
            **({"milestone": milestone} if milestone is not None else {}),
        }
    )
    if not store.exists(req.conn, "project", req.workspace_id, project_id):
        raise unprocessable(f"no project {project_id!r} in this workspace", "unknown_ref")
    backlog_lock(req, project_id)

    def same_or_conflict(existing: Doc) -> Reply:
        """A create of an existing id: compared with the body it was created with."""
        in_project_scope(req.principal, existing["project_id"])
        row = req.conn.execute(
            "SELECT created_hash FROM sortyard.backlog_entry WHERE workspace_id = %s AND id = %s",
            (req.workspace_id, entry_id),
        ).fetchone()
        if row is None or row[0] != created_hash:
            raise conflict(f"backlog entry {entry_id!r} was created with another body", "different")
        return Reply(200, admittability(req, existing))

    existing = read_entry(req, entry_id)
    if existing is not None:
        return same_or_conflict(existing)
    item = req.conn.execute(
        "SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s",
        (req.workspace_id, entry_id),
    ).fetchone()
    if item is not None:
        raise conflict(f"an item {entry_id!r} exists: the id is taken", "item_exists")
    refuse_unpickable(req, asked)
    rank, renumbered = place(req, project_id, entry_id, ("to", "bottom"))
    inserted = req.conn.execute(
        "INSERT INTO sortyard.backlog_entry (workspace_id, id, project_id, title, spec, lane,"
        " repository, base, risk_tier, blocked_by, needs, milestone, rank, source, created_hash)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT DO NOTHING RETURNING id",
        (
            req.workspace_id,
            entry_id,
            project_id,
            asked["title"],
            Jsonb(asked["spec"]),
            *(asked[key] for key in _BACKLOG_OPTIONAL),
            asked["blocked_by"],
            needs,
            milestone,
            rank,
            asked["source"],
            created_hash,
        ),
    ).fetchone()
    entry = found(read_entry(req, entry_id), "backlog entry", entry_id)
    if inserted is None:  # created at the same moment under another project's lock
        return same_or_conflict(entry)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "backlog_entry",
        entry_id,
        action="create",
        transition="create",
        before=None,
        after=entry,
        facts={"renumbered": renumbered} if renumbered else None,
    )
    return Reply(201, admittability(req, entry))


@handles("updateBacklogEntry")
def update_backlog_entry(req: Request) -> Reply:
    body = object_body(req)
    managed = sorted(set(body) - _BACKLOG_EDITABLE)
    if managed:
        raise conflict(f"not changed by an update: {managed}", "managed_field")
    changes = backlog_fields(body)
    if not changes:
        raise unprocessable("the body changes nothing")
    before = load_entry(req, lock=True)
    open_entry(before, "updated")
    if before["id"] in changes.get("blocked_by", ()):
        raise unprocessable("an entry is not blocked by itself")
    refuse_unpickable(req, {**before, **changes})
    after = save_entry(req, before, changes, "update")
    return Reply(200, admittability(req, after))


@handles("rankBacklogEntry")
def rank_backlog_entry(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"before", "after", "to"})
    if len(body) != 1:
        raise unprocessable("the body is one of {before: id}, {after: id}, {to: top|bottom}")
    ((how, anchor),) = body.items()
    if how == "to" and anchor not in ("top", "bottom"):
        raise unprocessable("to is top or bottom")
    if not isinstance(anchor, str) or not anchor:
        raise unprocessable(f"{how} names an entry")
    before = load_entry(req, lock=True)
    open_entry(before, "ranked")
    rank, renumbered = place(req, before["project_id"], before["id"], (how, anchor))
    facts: Doc = {how: anchor, **({"renumbered": renumbered} if renumbered else {})}
    return Reply(200, save_entry(req, before, {"rank": rank}, "rank", facts=facts))


@handles("dropBacklogEntry")
def drop_backlog_entry(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"reason"}, {"reason"})
    reason = non_empty_string(body, "reason")
    before = load_entry(req, lock=True)
    open_entry(before, "dropped")
    changes = {"state": "dropped", "drop_reason": reason}
    return Reply(
        200, save_entry(req, before, changes, "drop", reason=reason, facts={"reason": reason})
    )


_ADMIT_OVERRIDES = ("lane", "repository", "base", "risk_tier", "needs", "scope")


@handles("admitBacklogEntry")
def admit_backlog_entry(req: Request) -> Reply:
    """Admit an open entry as the item of the same id (or, when that id names an item that
    ended without merging, of a fresh id: `admission.fresh_id`), through admitItem's admission: the
    entry's fields, with lane, repository, base, risk tier and needs overridable by the body.
    The body may give the item's `scope` too (plan item X1), and the `runner` it is admitted on:
    refused 409 when the item would take another (`admit`). A refusal leaves the entry open.
    The item as admitted is kept on the entry's `admit` ledger Event, and an admitted entry
    answers it again, unchanged."""
    body = {} if req.body is None else object_body(req)
    closed(body, {*_ADMIT_OVERRIDES, "runner"})
    for key, value in body.items():
        valid = isinstance(value, list) and all(isinstance(each, str) for each in value)
        if key == "scope":  # the item's scope (plan item X1), checked as admitItem's
            if value is not None and not isinstance(value, dict):
                raise unprocessable("scope must be an object or null")
        elif not (valid if key == "needs" else isinstance(value, str) and value):
            raise unprocessable(
                f"{key} must be a list of strings"
                if key == "needs"
                else f"{key} must be a non-empty string"
            )
    # The entry's id is the item's: checked as admitItem's id before it is looked up.
    store.check_id(req.params["backlog_entry_id"], "id is not a valid id")
    entry = load_entry(req, lock=True)
    if entry["state"] == "dropped":
        raise conflict("a dropped entry is not admitted", "state")
    if entry["state"] == "admitted":
        return Reply(200, {"item": admitted_item(req, entry["id"]), "entry": entry})
    fields = ("project_id", "title", "spec", "lane", "repository", "base", "risk_tier")
    # An entry whose id names an item that ended without merging starts a new item under a
    # fresh id; the entry keeps its own, so what lists it in blocked_by waits on the new item.
    # A fresh id is reserved (committed) only once admission decides to start it (`admit`'s
    # `before_start`): a refused admission commits nothing.
    reserved: list[str] = []
    item_id = admission.fresh_id(req.conn, req.workspace_id, entry["id"], reserved.append)
    # Each blocker an admitted entry names is the item it was admitted as.
    blockers = [
        row[0]
        for row in req.conn.execute(
            f"SELECT {admission.entry_item('%s', 'b.id')} FROM unnest(%s::text[]) AS b(id)",
            (req.workspace_id, entry["blocked_by"]),
        ).fetchall()
    ]
    # The entry's declared needs, unless the body names others: an admission with no body (the
    # feeder's, a person's plain admit) starts the item the entry describes, needs included.
    kept = {"blocked_by": blockers, "needs": entry["needs"]}
    # The runner the caller admits on is a condition, never an override of the entry's spec.
    runner = body.pop("runner", None)
    asked = {"id": item_id, **{key: entry[key] for key in fields}, **kept, **body}
    # The entry's milestone is its item's (sy-backlog-milestones): a label, not a record of the
    # legacy milestone table, so admission does not look it up there.
    asked["milestone_id"] = entry["milestone"]
    text, lists, spec = admission_request({k: v for k, v in asked.items() if v is not None})
    text["milestone_label"] = True
    # The entry's runner is checked against the lane it is admitted on as that lane is now, as
    # the backlog checks it when filed: a runner the lane no longer lists is refused before
    # anything is started (sy-runner-defaults-from-lane), unless a person parked the entry. A
    # lane not known here is admission's to refuse (unknown-lane).
    # The check is admission's, made only before a new start (`admit`): a start the engine
    # confirms it took for this request is reconciled with, whatever the lane runs now.
    lane = text["lane"]
    policy = (
        (lambda asked_spec: unpickable(req, {"spec": asked_spec, "lane": lane}))
        if lane in kernel_lanes(req)
        else None
    )

    # An item admitted before with the same content (through admitItem) is taken as it is:
    # the entry still moves to admitted, so this call made a change and answers 201.
    def reserve_fresh() -> None:
        for each in reserved:
            reserve_id(req, entry["id"], each)

    _, item = admit(req, text, lists, spec, runner, policy, reserve_fresh)
    # The warnings of the item as admitted: its spec as stored (the lane and runner it took).
    stored = req.conn.execute(
        "SELECT spec FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
        (req.workspace_id, item_id),
    ).fetchone()
    admitted_spec = stored[0] if stored is not None else spec
    warned = admission.shown_warnings(spec, admitted=admitted_spec)
    facts = {"item_id": item_id, "item": item, "warnings": warned}
    after = save_entry(req, entry, {"state": "admitted"}, "admit", admitted_as=item_id, facts=facts)
    return Reply(201, {"item": item, "entry": after})


def reserve_id(req: Request, entry_id: str, item_id: str) -> None:
    """Record, committed on a connection of its own (as `keep_pin` commits the pin), that the
    entry `entry_id` is admitted as the item `item_id` (`admission.fresh_id`): if its start is
    taken and the answer lost, its retry knows the id, pin and workflow for its own, and no
    other entry's admission takes the id meanwhile."""

    def write(conn: Any) -> None:
        store.record(
            conn,
            req.workspace_id,
            req.actor,
            "backlog_entry",
            entry_id,
            action="update",
            transition=admission.RESERVE,
            before=None,
            after=None,
            facts={"item_id": item_id},
        )

    if req.kernel is None or req.kernel.connect is None:
        write(req.conn)
        return
    with req.kernel.connect() as conn:
        write(conn)


def admitted_item(req: Request, item_id: str) -> Doc:
    """The item an entry was admitted as, as its admission answered: kept on the entry's
    `admit` ledger Event, so a retry answers the same fields."""
    row = req.conn.execute(
        "SELECT doc -> 'facts' -> 'item' FROM sortyard.event WHERE object_kind = 'backlog_entry'"
        " AND object_id = %s AND transition = 'admit' AND workspace_id = %s"
        " ORDER BY seq DESC LIMIT 1",
        (item_id, req.workspace_id),
    ).fetchone()
    if row is None or row[0] is None:
        raise not_found("admission of entry", item_id)
    return dict(row[0])
