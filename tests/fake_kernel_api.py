"""A strict fake of the kernel's item operations of the Sortyard API, served over real HTTP.

It stands in for the API in tests of a client of it (`sortyard.services.red_main`,
`sortyard-notify`). It serves the five item operations of `spec/openapi.json` (admitItem,
getProjectQueue, getItem, getItemTimeline, requestItemChange) from items held in memory, and the
three notifier operations (claimDeliveries, recordDeliveryOutcome, submitNotificationAnswer)
over bind rows held in memory, and is held to that contract:

- every request is matched to an operation of the spec; a call to a path or method the spec
  does not document, or to an operation this fake does not serve, is refused and kept in
  `violations`, and so is a request body the documented schema refuses and a token whose role
  the operation's `x-sortyard-roles` does not list;
- every reply is checked before it is sent: its status must be one the operation declares,
  and its body must match the declared schema (the §3 JSON Schemas by `$ref`), else it is kept
  in `violations`.

Its behaviour is what the operations' descriptions say: admitting an id again with the same
content answers 200 and changes nothing, with other content 409, and an id that was withdrawn
422 (`ended-item`); the queue lists the items that are not terminal, oldest first; a request
is put on the item's timeline as a transition into the decision state and back, and the answer
`withdraw` sent by an operator ends the item withdrawn (the shipped decision policy). What the
kernel does to an item (`move`, `merge`) is the test's to arrange.

The notifier's operations are those of sortyard.api.notify, on a clock of the fake's own (it
moves only by `advance`): a test adds a pending binding with its bind notification and one
pending send delivery (`bind`); a claim hands out pending rows, and rows whose lease has lapsed
(closing the lapsed attempt `lease_lapsed`), each under a new lease with an attempt record, and
closes a row `ineligible` at claim whose binding is no longer pending or whose channel is not in
`notify_channels`, or `expired` past its notification's expiry; an outcome is recorded only
under the lease that holds the row (else 409), and `permanent` marks a live binding failing;
a confirm from the bound address proves a pending binding, and the same interaction again
answers the stored result. `claim_nothing` makes a claim answer no row.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import pathlib
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlsplit

import jsonschema  # type: ignore[import-untyped]
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from sortyard.telemetry import trace_id

SPEC = pathlib.Path(__file__).resolve().parent.parent / "spec"
OPENAPI_ID = "https://sortyard.ai/spec/openapi.json"
OPENAPI = json.loads((SPEC / "openapi.json").read_text())
# The definitions an item admitted with nothing adopted runs under: the image's (SY-DEC-040).
DEFAULTS = {
    kind: {"kind": kind, "scope": "default", "project_id": None, "version": None}
    for kind in ("state-table", "decision-policy", "dependency-set", "layer-stack")
}
SERVED = (
    "admitItem",
    "getProjectQueue",
    "listItems",
    "getItem",
    "getItemTimeline",
    "requestItemChange",
    "amendItem",
    "claimDeliveries",
    "recordDeliveryOutcome",
    "submitNotificationAnswer",
    "createBacklogEntry",
    "listBacklog",
    "updateBacklogEntry",
    "rankBacklogEntry",
    "dropBacklogEntry",
)
EPOCH = dt.datetime(2026, 11, 24, 20, tzinfo=dt.UTC)
BIND_TTL = dt.timedelta(minutes=15)
WHEN = "2026-11-24T20:00:00Z"
PROBLEM = "application/problem+json"


def _pointer(*parts: str) -> str:
    return "/".join(p.replace("~", "~0").replace("/", "~1") for p in parts)


def _registry() -> Registry[Any]:
    resources = [(OPENAPI_ID, OPENAPI)]
    for path in sorted(SPEC.glob("*.schema.json")):
        document = json.loads(path.read_text())
        resources.append((document["$id"], document))
    return Registry().with_resources(
        (uri, DRAFT202012.create_resource(doc)) for uri, doc in resources
    )


@dataclass(frozen=True)
class Operation:
    id: str
    method: str
    template: str
    pattern: re.Pattern[str]
    spec: Mapping[str, Any]


class Contract:
    """spec/openapi.json as request and response validators."""

    def __init__(self) -> None:
        self.registry = _registry()
        self.operations: list[Operation] = []
        for template, item in OPENAPI["paths"].items():
            pattern = re.compile(re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", template))
            for method, op in item.items():
                if method in ("get", "post", "patch", "put", "delete"):
                    self.operations.append(
                        Operation(op["operationId"], method.upper(), template, pattern, op)
                    )

    def find(self, method: str, path: str) -> tuple[Operation, dict[str, str]] | None:
        for operation in self.operations:
            matched = operation.pattern.fullmatch(path)
            if matched and operation.method == method:
                return operation, {k: unquote(v) for k, v in matched.groupdict().items()}
        return None

    def operation(self, operation_id: str) -> Operation:
        return next(each for each in self.operations if each.id == operation_id)

    def _errors(self, ref: str, value: Any) -> list[str]:
        validator = jsonschema.Draft202012Validator({"$ref": ref}, registry=self.registry)
        return sorted(
            f"{'/'.join(str(p) for p in error.absolute_path) or '.'}: {error.message}"
            for error in validator.iter_errors(value)
        )

    def request_errors(self, operation: Operation, body: Any) -> list[str]:
        declared = operation.spec.get("requestBody")
        if declared is None:
            return [] if body is None else ["a body where none is documented"]
        if body is None:
            return ["no body where one is required"] if declared.get("required") else []
        base = _pointer(operation.template, operation.method.lower(), "requestBody")
        ref = f"{OPENAPI_ID}#/paths/{base}/content/application~1json/schema"
        return [f"body {error}" for error in self._errors(ref, body)]

    def response_errors(
        self, operation: Operation, status: int, media: str, payload: Any
    ) -> list[str]:
        declared = operation.spec["responses"].get(str(status))
        if declared is None:
            return [f"status {status} is not declared"]
        base = f"{OPENAPI_ID}#/paths/" + _pointer(
            operation.template, operation.method.lower(), "responses", str(status)
        )
        if "$ref" in declared:
            base = f"{OPENAPI_ID}{declared['$ref']}"
            declared = OPENAPI["components"]["responses"][declared["$ref"].rsplit("/", 1)[1]]
        content = declared.get("content")
        if not content:
            return [] if payload is None else ["a body where none is declared"]
        if media not in content:
            return [f"media type {media} is not declared for {status}"]
        return self._errors(f"{base}/{_pointer('content', media, 'schema')}", payload)


class Refused(Exception):
    def __init__(self, status: int, detail: str, reason: str = "") -> None:
        super().__init__(detail)
        self.status, self.detail, self.reason = status, detail, reason


@dataclass
class FakeItem:
    admitted: dict[str, Any]
    position: int
    state: str | None = "admitted"
    state_kind: str | None = "queue"
    events: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Seen:
    operation: str
    method: str
    path: str
    body: Any
    role: str


@dataclass
class FakeBinding:
    id: str
    channel: str
    address: str
    material: dict[str, str]
    state: str = "pending"


@dataclass
class FakeNotification:
    id: str
    binding_id: str
    expires_at: dt.datetime
    used: bool = False
    results: dict[str, Any] = field(default_factory=dict)


@dataclass
class FakeDelivery:
    id: str
    notification_id: str
    state: str = "pending"
    attempts: int = 0
    lease_id: str | None = None
    lease_until: dt.datetime | None = None
    delivery_ref: str | None = None
    last_error: str | None = None


@dataclass
class FakeAttempt:
    delivery_id: str
    attempt: int
    lease_id: str
    outcome: str | None = None


@dataclass(frozen=True)
class BindRow:
    """What `bind` made: the binding, its bind notification and its send delivery."""

    binding: str
    notification: str
    delivery: str


class FakeKernelApi:
    def __init__(self, workspace: str, lanes: Mapping[str, set[str]]) -> None:
        self.contract = Contract()
        self.workspace = workspace
        self.lanes = {name: set(repos) for name, repos in lanes.items()}  # lane -> repositories
        self.tokens: dict[str, tuple[str, str | None]] = {}  # token -> (role, project)
        self.items: dict[str, FakeItem] = {}
        self.backlog: dict[str, dict[str, Any]] = {}  # entry id -> entry, as the API answers
        self.requests: list[Seen] = []
        self.replies: list[tuple[str, int, Any]] = []
        self.violations: list[str] = []
        # Changes a reply before it is checked and sent: how a test makes the fake wrong.
        self.mutate: Callable[[str, Any], Any] | None = None
        # Answers requestItemChange refuses (422), as for an item whose pinned table lists none.
        self.refused_answers: set[str] = set()
        # Operations that answer 503 (the API cannot take them now), each for that many calls.
        self.unavailable: dict[str, int] = {}
        self.url = "http://fake.invalid"
        self._lock = threading.Lock()
        self._seq = 0
        # The notifier's side.
        self.notify_channels: set[str] = set()
        self.bindings: dict[str, FakeBinding] = {}
        self.notifications: dict[str, FakeNotification] = {}
        self.deliveries: dict[str, FakeDelivery] = {}
        self.attempts: list[FakeAttempt] = []
        self.claim_nothing = False
        self.now = EPOCH
        self._ids = itertools.count(1)

    # What a test arranges.

    def token(self, role: str = "operator", project: str | None = None) -> str:
        value = f"sy_fake_{len(self.tokens)}"
        self.tokens[value] = (role, project)
        return value

    def move(self, item: str, state: str, kind: str = "work") -> None:
        """The kernel takes the item to a state."""
        self._transition(self.items[item], "outcome", state, kind, {})

    def merge(self, item: str) -> None:
        self.move(item, "merged", "terminal")

    def admit_entry(self, entry: str, state: str = "admitted", kind: str = "queue") -> None:
        """The entry was admitted as an item (by the feeder or a person), now in `state`."""
        self.backlog[entry].update(
            state="admitted", item_id=entry, item_state=state, item_state_kind=kind
        )
        made = self.backlog[entry]
        item = self.items.setdefault(
            entry,
            FakeItem(
                {k: made[k] for k in ("id", "project_id", "lane", "repository", "spec", "title")},
                len(self.items),
            ),
        )
        item.state, item.state_kind = state, kind

    def verify(self) -> None:
        assert not self.violations, self.violations

    def seen(self, operation: str) -> list[Seen]:
        return [each for each in self.requests if each.operation == operation]

    def open_ids(self) -> list[str]:
        return [i for i, item in self.items.items() if item.state_kind != "terminal"]

    def bind(
        self, channel: str, address: str, material: Mapping[str, str] | None = None
    ) -> BindRow:
        """A pending binding with its bind notification and one pending send delivery."""
        with self._lock:
            n = next(self._ids)
            binding = FakeBinding(f"bnd-{n}", channel, address, dict(material or {}))
            note = FakeNotification(f"note-{n}", binding.id, self.now + BIND_TTL)
            delivery = FakeDelivery(f"dlv-{n}", note.id)
            self.bindings[binding.id] = binding
            self.notifications[note.id] = note
            self.deliveries[delivery.id] = delivery
            return BindRow(binding.id, note.id, delivery.id)

    def advance(self, seconds: float) -> None:
        """The fake's clock moves on."""
        with self._lock:
            self.now += dt.timedelta(seconds=seconds)

    def attempts_of(self, delivery: str) -> list[FakeAttempt]:
        return [each for each in self.attempts if each.delivery_id == delivery]

    # The API.

    def handle(
        self, method: str, target: str, headers: Mapping[str, str], raw: bytes
    ) -> tuple[int, str, Any]:
        with self._lock:
            path = urlsplit(target).path
            found = self.contract.find(method, path)
            if found is None:
                self.violations.append(f"undocumented call: {method} {path}")
                return 404, PROBLEM, self._problem(404, "no such operation")
            operation, params = found
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = raw.decode(errors="replace")
            role = ""
            try:
                if operation.id not in SERVED:
                    self.violations.append(f"unserved operation: {operation.id}")
                    raise Refused(404, f"{operation.id} is not served by this fake")
                scheme, _, credential = headers.get("authorization", "").partition(" ")
                if scheme != "Bearer" or credential not in self.tokens:
                    raise Refused(401, "no valid bearer token")
                role, project = self.tokens[credential]
                if params["workspace_id"] != self.workspace:
                    raise Refused(404, "no such workspace")
                if role not in operation.spec["x-sortyard-roles"]:
                    self.violations.append(f"{operation.id}: role {role} is not allowed")
                    raise Refused(403, f"role {role} may not {operation.id}")
                problems = self.contract.request_errors(operation, body)
                if problems:
                    self.violations += [f"{operation.id}: {each}" for each in problems]
                    raise Refused(400, "; ".join(problems))
                if self.unavailable.get(operation.id, 0) > 0:
                    self.unavailable[operation.id] -= 1
                    raise Refused(503, f"{operation.id} is unavailable now")
                handler = getattr(self, "_" + re.sub(r"([A-Z])", r"_\1", operation.id).lower())
                status, payload = handler(params, body, role, project)
                media = "application/json"
            except Refused as refused:
                status, media = refused.status, PROBLEM
                payload = self._problem(refused.status, refused.detail, refused.reason)
            self.requests.append(Seen(operation.id, method, path, body, role))
            if self.mutate is not None:
                payload = self.mutate(operation.id, payload)
            self.violations += [
                f"{operation.id} {status} reply: {problem}"
                for problem in self.contract.response_errors(operation, status, media, payload)
            ]
            self.replies.append((operation.id, status, payload))
            return status, media, payload

    def _problem(self, status: int, detail: str, reason: str = "") -> dict[str, Any]:
        found: dict[str, Any] = {"type": "about:blank", "title": "Refused", "status": status}
        found["detail"] = detail
        if reason:
            found["reason_code"] = reason
        return found

    def _in_scope(self, project: str | None, item: FakeItem) -> None:
        if project is not None and item.admitted["project_id"] != project:
            raise Refused(403, "the item is outside the token's project")

    def _item(self, params: Mapping[str, str], project: str | None) -> FakeItem:
        item = self.items.get(params["item_id"])
        if item is None:
            raise Refused(404, f"no item {params['item_id']!r}")
        self._in_scope(project, item)
        return item

    def _transition(
        self,
        item: FakeItem,
        cause: str,
        state: str,
        kind: str,
        facts: Mapping[str, Any],
    ) -> None:
        self._seq += 1
        item.events.append(
            {
                "id": f"evt-{self._seq}",
                "workspace_id": self.workspace,
                "seq": self._seq,
                "ts": WHEN,
                "actor": {"kind": "system", "id": "sortyard-kernel"},
                "object": {"kind": "item", "id": item.admitted["id"]},
                "transition": {"name": cause, "from": item.state, "to": state},
                "facts": {"cause": cause, **facts},
                "refs": [],
            }
        )
        item.state, item.state_kind = state, kind

    def _admitted(self, item: FakeItem) -> dict[str, Any]:
        body = item.admitted
        return {
            "id": body["id"],
            "project_id": body["project_id"],
            "lane": body["lane"],
            "repository": body["repository"],
            "base": body.get("base", "main"),
            "needs": [f"repository:{body['repository']}", *body.get("needs", [])],
            "blocked_by": sorted(set(body.get("blocked_by", []))),
            "workflow_id": f"item/{self.workspace}/{body['id']}",
        }

    def _admit_item(
        self, params: Any, body: dict[str, Any], role: str, project: str | None
    ) -> tuple[int, Any]:
        if project is not None and body["project_id"] != project:
            raise Refused(403, "the project is outside the token's scope")
        reasons = []
        spec = body["spec"]
        if not isinstance(spec.get("outcome"), str) or not spec["outcome"].strip():
            reasons.append("no-outcome: the spec states no outcome")
        tests = spec.get("acceptance")
        if (
            not isinstance(tests, list)
            or not tests
            or not all(isinstance(t, dict) and t.get("test") and t.get("name") for t in tests)
        ):
            reasons.append("no-acceptance-test: the spec names no acceptance test")
        if body["repository"] not in self.lanes.get(body["lane"], set()):
            reasons.append(f"undeclared-need: lane {body['lane']!r} lacks {body['repository']}")
        if reasons:
            raise Refused(422, "; ".join(reasons), "admission")
        known = self.items.get(body["id"])
        if known is not None:
            if known.state == "withdrawn":
                raise Refused(422, f"ended-item: {body['id']!r} is withdrawn", "admission")
            if known.admitted != body:
                raise Refused(409, "admitted before with other content", "different_item")
            return 200, self._admitted(known)
        item = self.items[body["id"]] = FakeItem(dict(body), len(self.items))
        self._transition(item, "start", "admitted", "queue", {})
        return 201, self._admitted(item)

    # The backlog (createBacklogEntry, listBacklog, updateBacklogEntry, rankBacklogEntry,
    # dropBacklogEntry): entries kept as the API answers them, ranked by `rank` (lower first).

    def _changed(self) -> str:
        """The API's clock for a backlog write (`updated_at = now()`): each write is later."""
        self._writes = getattr(self, "_writes", 0) + 1
        at = dt.datetime(2026, 11, 24, 20, tzinfo=dt.UTC) + dt.timedelta(seconds=self._writes)
        return at.isoformat().replace("+00:00", "Z")

    def _entry(self, params: Mapping[str, str], project: str | None) -> dict[str, Any]:
        entry = self.backlog.get(params["backlog_entry_id"])
        if entry is None:
            raise Refused(404, "no such backlog entry")
        if project is not None and entry["project_id"] != project:
            raise Refused(403, "the project is outside the token's scope")
        return entry

    def _create_backlog_entry(
        self, params: Any, body: dict[str, Any], role: str, project: str | None
    ) -> tuple[int, Any]:
        if project is not None and body["project_id"] != project:
            raise Refused(403, "the project is outside the token's scope")
        known = self.backlog.get(body["id"])
        if known is not None:
            if known["spec"] != body["spec"] or known["title"] != body["title"]:
                raise Refused(409, "filed before with other content", "different_entry")
            return 200, known
        ranks = [each["rank"] for each in self.backlog.values()] or [0.0]
        entry = self.backlog[body["id"]] = {
            "id": body["id"],
            "project_id": body["project_id"],
            "title": body["title"],
            "spec": body["spec"],
            "lane": body.get("lane"),
            "repository": body.get("repository"),
            "base": body.get("base"),
            "risk_tier": body.get("risk_tier"),
            "blocked_by": sorted(set(body.get("blocked_by", []))),
            "needs": list(dict.fromkeys(body.get("needs", []))),
            "milestone": body.get("milestone"),
            "rank": max(ranks) + 1.0,
            "state": "open",
            "drop_reason": None,
            "source": body.get("source", "native"),
            "created_at": (now := self._changed()),
            "updated_at": now,
            "item_id": None,
            "item_state": None,
            "item_state_kind": None,
        }
        return 201, entry

    def _list_backlog(
        self, params: Mapping[str, str], body: Any, role: str, project: str | None
    ) -> tuple[int, Any]:
        if project is not None and params["project_id"] != project:
            raise Refused(403, "the project is outside the token's scope")
        for entry in self.backlog.values():  # an admitted entry shows its item's state
            item = self.items.get(str(entry.get("item_id")))
            if entry["state"] == "admitted" and item is not None:
                entry.update(item_state=item.state, item_state_kind=item.state_kind)
        listed = sorted(
            (e for e in self.backlog.values() if e["project_id"] == params["project_id"]),
            key=lambda e: e["rank"],
        )
        return 200, {"items": listed}

    def _update_backlog_entry(
        self, params: Mapping[str, str], body: dict[str, Any], role: str, project: str | None
    ) -> tuple[int, Any]:
        entry = self._entry(params, project)
        if entry["state"] != "open":
            raise Refused(409, f"the entry is {entry['state']}")
        entry.update(body, updated_at=self._changed())
        return 200, entry

    def _rank_backlog_entry(
        self, params: Mapping[str, str], body: dict[str, Any], role: str, project: str | None
    ) -> tuple[int, Any]:
        entry = self._entry(params, project)
        ranks = [e["rank"] for e in self.backlog.values() if e is not entry] or [0.0]
        if body.get("to") == "top":
            entry["rank"] = min(ranks) - 1.0
        elif body.get("to") == "bottom":
            entry["rank"] = max(ranks) + 1.0
        else:
            raise Refused(400, "this fake ranks to top or bottom only")
        entry["updated_at"] = self._changed()
        return 200, entry

    def _drop_backlog_entry(
        self, params: Mapping[str, str], body: dict[str, Any], role: str, project: str | None
    ) -> tuple[int, Any]:
        entry = self._entry(params, project)
        if entry["state"] != "open":
            raise Refused(409, f"the entry is {entry['state']}")
        entry.update(state="dropped", drop_reason=body["reason"], updated_at=self._changed())
        return 200, entry

    def _get_project_queue(
        self, params: Mapping[str, str], body: Any, role: str, project: str | None
    ) -> tuple[int, Any]:
        if project is not None and params["project_id"] != project:
            raise Refused(403, "the project is outside the token's scope")
        listed = sorted(
            (
                item
                for item in self.items.values()
                if item.admitted["project_id"] == params["project_id"]
                and item.state_kind != "terminal"
            ),
            key=lambda item: item.position,
        )
        return 200, {
            "items": [
                {
                    "id": item.admitted["id"],
                    "title": item.admitted["title"],
                    "milestone_id": None,
                    "risk_tier": item.admitted.get("risk_tier", "medium"),
                    "state": item.state,
                    "owner": None,
                    "limit": None,
                    "reason": None,
                    "entered_at": WHEN,
                    "age_seconds": 0,
                    "blocked_by": [],
                    "ended_blockers": {},
                }
                for item in listed
            ]
        }

    def _list_items(
        self, params: Mapping[str, str], body: Any, role: str, project: str | None
    ) -> tuple[int, Any]:
        """Every item of the project, ended ones included, oldest first (one page)."""
        if project is not None and params["project_id"] != project:
            raise Refused(403, "the project is outside the token's scope")
        listed = sorted(
            (i for i in self.items.values() if i.admitted["project_id"] == params["project_id"]),
            key=lambda item: item.position,
        )
        return 200, {
            "items": [
                {
                    "id": item.admitted["id"],
                    "title": item.admitted["title"],
                    "milestone_id": None,
                    "lane": item.admitted.get("lane"),
                    "repository": item.admitted.get("repository"),
                    "state": item.state,
                    "state_kind": item.state_kind,
                    "entered_at": WHEN,
                }
                for item in listed
            ],
            "next_cursor": None,
        }

    def _get_item(
        self, params: Mapping[str, str], body: Any, role: str, project: str | None
    ) -> tuple[int, Any]:
        item = self._item(params, project)
        admitted = self._admitted(item)
        return 200, {
            **admitted,
            "milestone_id": None,
            "title": item.admitted["title"],
            "risk_tier": item.admitted.get("risk_tier", "medium"),
            "spec": item.admitted["spec"],
            "blocks": [],
            "state": item.state,
            "state_kind": item.state_kind,
            "owner": None,
            "limit": None,
            "reason": None,
            "entered_at": WHEN,
            "detail": {},
            "definitions": DEFAULTS,
            "stop": None,  # the fake's items are never stopped (getItem's `stop`)
            "trace_id": trace_id(self.workspace, item.admitted["id"]),  # getItem's (I123, traces)
        }

    def _get_item_timeline(
        self, params: Mapping[str, str], body: Any, role: str, project: str | None
    ) -> tuple[int, Any]:
        return 200, {"items": list(self._item(params, project).events), "definitions": DEFAULTS}

    def _request_item_change(
        self, params: Mapping[str, str], body: dict[str, Any], role: str, project: str | None
    ) -> tuple[int, Any]:
        item = self._item(params, project)
        if item.state_kind == "terminal":
            raise Refused(409, "the item has no running workflow", "no_workflow")
        if body["answer"] in self.refused_answers:
            # As the real handler answers an item whose pinned table lists no such answer.
            raise Refused(422, f"the answer {body['answer']!r} does not fit", "answer")
        self._seq += 1
        request = {
            "id": f"req-{self._seq}",
            "answer": body["answer"],
            "reason": body["reason"],
            "by": {"kind": "operator", "id": "op", "role": role},
        }
        before, kind = item.state, item.state_kind
        assert before is not None and kind is not None
        self._transition(item, "request", "decision", "decision", {"request": request})
        if body["answer"] == "withdraw" and role == "operator":
            self._transition(item, "decision", "withdrawn", "terminal", {})
        else:
            self._transition(item, "decision", before, kind, {})
        return 202, {
            "id": request["id"],
            "item_id": item.admitted["id"],
            "answer": body["answer"],
            "reason": body["reason"],
        }

    def _amend_item(
        self, params: Mapping[str, str], body: dict[str, Any], role: str, project: str | None
    ) -> tuple[int, Any]:
        """As the real handler: an item not in its queue refuses (409 in_work); the new spec,
        whole, is the next input version, and the timeline gets one `amend` Event."""
        item = self._item(params, project)
        if item.state_kind != "queue":
            raise Refused(409, f"item {params['item_id']!r} is in work", "in_work")
        version = getattr(item, "version", 1)
        if "spec" in body and body["spec"] != item.admitted["spec"]:
            before = item.admitted["spec"]
            item.admitted = {**item.admitted, "spec": body["spec"]}
            version += 1
            item.version = version  # type: ignore[attr-defined]
            self._seq += 1
            item.events.append(
                {
                    "id": f"evt-{self._seq}",
                    "workspace_id": self.workspace,
                    "seq": self._seq,
                    "ts": WHEN,
                    "actor": {"kind": "operator", "id": "op"},
                    "object": {"kind": "item", "id": item.admitted["id"]},
                    "transition": {"name": "amend", "from": item.state, "to": item.state},
                    "facts": {
                        "cause": "amend",
                        "reason": body["reason"],
                        "changed": {"spec": {"from": before, "to": body["spec"]}},
                    },
                    "refs": [],
                }
            )
        return 200, {
            "item_id": item.admitted["id"],
            "version": version,
            "inputs": {
                "spec": item.admitted["spec"],
                "scope": None,
                "blocked_by": sorted(set(item.admitted.get("blocked_by", []))),
                "priority": None,
            },
        }

    # The notifier's operations.

    def _iso(self, when: dt.datetime) -> str:
        return when.isoformat().replace("+00:00", "Z")

    def _close_attempt(self, delivery: FakeDelivery, outcome: str) -> None:
        for each in self.attempts:
            mine = each.delivery_id == delivery.id and each.lease_id == delivery.lease_id
            if mine and each.outcome is None:
                each.outcome = outcome

    def _claim_deliveries(
        self, params: Mapping[str, str], body: Any, role: str, project: str | None
    ) -> tuple[int, Any]:
        body = body or {}
        limit, lease = body.get("limit", 10), body.get("lease_seconds", 60)
        claimed: list[dict[str, Any]] = []
        if self.claim_nothing:
            return 200, {"items": claimed}
        for delivery in self.deliveries.values():
            if len(claimed) >= limit:
                break
            lapsed = (
                delivery.state == "claimed"
                and delivery.lease_until is not None
                and delivery.lease_until <= self.now
            )
            if delivery.state != "pending" and not lapsed:
                continue
            if lapsed:
                self._close_attempt(delivery, "lease_lapsed")
            note = self.notifications[delivery.notification_id]
            binding = self.bindings[note.binding_id]
            if note.expires_at <= self.now:
                delivery.state, delivery.lease_id, delivery.lease_until = "expired", None, None
                continue
            if (
                note.used
                or binding.state != "pending"
                or binding.channel not in self.notify_channels
            ):
                delivery.state, delivery.lease_id, delivery.lease_until = "ineligible", None, None
                continue
            delivery.attempts += 1
            delivery.state = "claimed"
            delivery.lease_id = f"lease-{next(self._ids)}"
            delivery.lease_until = self.now + dt.timedelta(seconds=lease)
            self.attempts.append(FakeAttempt(delivery.id, delivery.attempts, delivery.lease_id))
            claimed.append(
                {
                    "id": delivery.id,
                    "kind": "send",
                    "attempt": delivery.attempts,
                    "lease_id": delivery.lease_id,
                    "lease_until": self._iso(delivery.lease_until),
                    "notification": {
                        "id": note.id,
                        "kind": "bind",
                        "binding_id": binding.id,
                        "expires_at": self._iso(note.expires_at),
                    },
                    "address": {
                        "channel": binding.channel,
                        "value": binding.address,
                        "material": dict(binding.material),
                    },
                }
            )
        return 200, {"items": claimed}

    def _record_delivery_outcome(
        self, params: Mapping[str, str], body: dict[str, Any], role: str, project: str | None
    ) -> tuple[int, Any]:
        delivery = self.deliveries.get(params["delivery_id"])
        if delivery is None:
            raise Refused(404, f"no delivery {params['delivery_id']!r}")
        outcome, ref = body["outcome"], body.get("delivery_ref")
        if outcome == "sent" and not ref:
            raise Refused(422, "a sent outcome carries the delivery_ref")
        held = (
            delivery.state == "claimed"
            and delivery.lease_id == body["lease_id"]
            and delivery.lease_until is not None
            and delivery.lease_until > self.now
        )
        if not held:
            raise Refused(409, "this delivery is not held under that lease", "lease_not_held")
        self._close_attempt(delivery, outcome)
        delivery.state = {"sent": "sent", "retryable": "pending", "permanent": "failed"}[outcome]
        delivery.lease_id = delivery.lease_until = None
        if outcome == "sent":
            delivery.delivery_ref, delivery.last_error = ref, None
        else:
            delivery.last_error = body.get("error")
        binding = self.bindings[self.notifications[delivery.notification_id].binding_id]
        if outcome == "permanent" and binding.state == "live":
            binding.state = "failing"
        return 200, {"id": delivery.id, "state": delivery.state, "delivery_ref": ref}

    def _submit_notification_answer(
        self, params: Mapping[str, str], body: dict[str, Any], role: str, project: str | None
    ) -> tuple[int, Any]:
        note = self.notifications.get(body["notification_id"])
        if note is None:
            raise Refused(404, f"no notification {body['notification_id']!r}")
        asked = {"answer": body["answer"], "address": body["address"]}
        stored = note.results.get(body["interaction"])
        if stored is not None:
            if stored["asked"] != asked:
                raise Refused(409, "this interaction was answered otherwise", "interaction_reused")
            return 200, stored["result"]
        if body["answer"] != "confirm":
            raise Refused(422, "a bind notification's answer is confirm", "not_confirm")
        binding = self.bindings[note.binding_id]
        if note.used:
            raise Refused(409, "this notification was already answered", "used")
        if note.expires_at <= self.now:
            raise Refused(409, "this notification has expired", "expired")
        if binding.state != "pending":
            raise Refused(409, f"the binding is {binding.state}, not pending", "not_pending")
        address = body["address"]
        if (address["channel"], address["value"]) != (binding.channel, binding.address):
            raise Refused(403, "the answer came from another address", "wrong_address")
        binding.state, note.used = "proven", True
        result = {
            "notification_id": note.id,
            "interaction": body["interaction"],
            "binding_id": binding.id,
            "state": "proven",
        }
        note.results[body["interaction"]] = {"asked": asked, "result": result}
        return 200, result


class _Handler(BaseHTTPRequestHandler):
    fake: FakeKernelApi

    def _serve(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status, media, payload = self.fake.handle(
            self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, raw
        )
        data = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

    def log_message(self, format: str, *args: Any) -> None:
        return


@contextmanager
def serving(fake: FakeKernelApi) -> Iterator[str]:
    """Serve the fake over HTTP on a free local port; yields (and sets `fake.url` to) its URL."""
    handler = type("Handler", (_Handler,), {"fake": fake})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    # A short poll: shutdown waits for the loop's next look, half a second by default.
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield fake.url
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
