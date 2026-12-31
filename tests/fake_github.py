"""A strict fake of the part of GitHub's REST API the GitHub port calls, served over real HTTP.

The fake holds repositories, branches, pull requests, check runs and installation tokens, and
the Actions workflows, workflow runs and workflow files the red-main observer reads
(`workflow`, `workflow_run`, `delete_file`). It answers in GitHub's JSON. It is held to
GitHub's published API description, vendored as `tests/contracts/github/fragment.json`
(`Contract`):

- a call to a path or method outside the fragment, an undocumented query parameter or body
  field, a body that does not match the documented request schema, or a missing API header is
  refused and kept in `violations`;
- every reply is checked against the documented response schema of its endpoint and status
  before it is sent; a reply that does not match is kept in `violations` too.

`verify()` fails on any violation; the tests call it when they are done. It also refuses what
GitHub refuses: a JSON web token it cannot verify with the App's public key or that lives longer
than ten minutes, a token used on a repository it was not minted for or for a permission it
does not carry, or that was revoked (`revoked`: refused on every call and on a push,
`push_with`) (the permission each endpoint needs is the one GitHub's REST reference names,
and `ALSO_NEEDS` adds what GitHub asks beyond it in practice),
a merge whose `sha` is not the head, a merge of a merged pull request. More Apps can be
installed (`install`): an App's web token finds and mints only its own installations, and
`minted_by` says which App minted each token.
"""

from __future__ import annotations

import base64
import hashlib
import json
import pathlib
import re
import threading
import time
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from jsonschema import Draft4Validator  # type: ignore[import-untyped]

# A throwaway GitHub App for the tests: its id, its key, and the key as the client is given it.
APP_ID = "4242"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption(),
)
# A second App, for the tests of a deployment with more than one (SY-GITHUB-APP-PER-REPO).
OTHER_APP_ID = "6000359"
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_PEM = OTHER_KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption(),
)
FRAGMENT = pathlib.Path(__file__).parent / "contracts" / "github" / "fragment.json"
DOCS = "https://docs.github.com/rest"
API = "https://api.github.com"
WHEN = "2026-01-01T00:00:00Z"
LEVELS = {"read": 1, "write": 2}
# Statuses GitHub gives on any endpoint (bad credentials, no access, not found), which the
# description does not repeat per endpoint; their body is the basic error.
GENERAL = (401, 403, 404)
# What an installation is granted unless a test says otherwise.
GRANTED = {
    "contents": "write",
    "pull_requests": "write",
    "checks": "read",
    "workflows": "write",
    "actions": "read",
    "merge_queues": "write",
}
# The permission each endpoint needs, from the REST reference's fine-grained permission notes.
NEEDS = {
    "pulls/list": ("pull_requests", "read"),
    "pulls/get": ("pull_requests", "read"),
    "pulls/create": ("pull_requests", "write"),
    "pulls/update-branch": ("pull_requests", "write"),
    "pulls/merge": ("contents", "write"),
    "pulls/update": ("pull_requests", "write"),
    # A comment on a pull request takes Issues or Pull requests write; the App asks the latter.
    "issues/create-comment": ("pull_requests", "write"),
    "issues/update-comment": ("pull_requests", "write"),
    "issues/list-comments": ("pull_requests", "read"),
    "repos/get-branch": ("contents", "read"),
    "checks/list-for-ref": ("checks", "read"),
    "git/list-matching-refs": ("contents", "read"),
    "git/create-ref": ("contents", "write"),
    "git/delete-ref": ("contents", "write"),
    "git/get-commit": ("contents", "read"),
    "repos/compare-commits": ("contents", "read"),
    # Every installation token reads a repository's metadata; no permission is asked for it.
    "repos/get": ("metadata", "read"),
    "repos/get-content": ("contents", "read"),
    "actions/list-repo-workflows": ("actions", "read"),
    "actions/list-workflow-runs": ("actions", "read"),
    "actions/get-workflow-run": ("actions", "read"),
    "actions/download-job-logs-for-workflow-run": ("actions", "read"),
    "actions/get-job-for-workflow-run": ("actions", "read"),
    "actions/list-jobs-for-workflow-run-attempt": ("actions", "read"),
    "actions/re-run-job-for-workflow-run": ("actions", "write"),
}
# What GitHub asks of a token beyond the reference's note, as it answers in practice: it
# refuses to open a pull request for a token that cannot read the repository's contents, with
# a 422 whose errors say why (seen on noncelogic/sortyard-canary on 2026-11-24, SORTYARD-178:
# pull_requests:write alone was refused, with contents:read added the same call succeeded).
ALSO_NEEDS = {
    "pulls/create": (
        ("contents", "read"),
        {"resource": "PullRequest", "code": "custom", "message": "not all refs are readable"},
    ),
}
# The words of GitHub's GraphQL schema the merge queue's two documents may use (keywords,
# fields, arguments, types, enum values, the fragment's type), per
# https://docs.github.com/graphql/reference (PullRequest, MergeQueueEntry,
# RemovedFromMergeQueueEvent, Mutation.enqueuePullRequest), and each document's variables.
GRAPHQL_WORDS = frozenset(
    {
        "query", "mutation", "on", "String", "Int", "ID", "GitObjectID",
        "repository", "owner", "name", "pullRequest", "number", "id", "isMergeQueueEnabled",
        "mergeQueueEntry", "state", "headCommit", "oid", "timelineItems", "last", "first",
        "itemTypes", "REMOVED_FROM_MERGE_QUEUE_EVENT", "nodes", "RemovedFromMergeQueueEvent",
        "reason", "beforeCommit", "enqueuePullRequest", "input", "pullRequestId",
        "expectedHeadOid", "head", "merged", "headRefOid", "mergeCommit", "__typename",
        "PULL_REQUEST_COMMIT", "HEAD_REF_FORCE_PUSHED_EVENT", "PullRequestCommit", "commit",
        "HeadRefForcePushedEvent", "afterCommit",
    }
)  # fmt: skip
GRAPHQL_VARIABLES: dict[str, dict[str, type]] = {
    "query": {"owner": str, "name": str, "number": int},
    "mutation": {"id": str, "head": str},
}
REVOKE = "apps/revoke-installation-access-token"
APP_OPERATIONS = ("apps/get-repo-installation", "apps/create-installation-access-token")


def _json_schema(node: Any) -> Any:
    """An OpenAPI 3.0 schema as JSON Schema draft 4: `nullable` becomes a null alternative."""
    if isinstance(node, list):
        return [_json_schema(each) for each in node]
    if not isinstance(node, dict):
        return node
    converted = {
        key: {name: _json_schema(each) for name, each in value.items()}
        if key == "properties"
        else _json_schema(value)
        for key, value in node.items()
        if key != "nullable"
    }
    if node.get("nullable") is True:
        return {"anyOf": [converted, {"type": "null"}]}
    return converted


def _status(run: Mapping[str, Any]) -> str:
    """A run with a conclusion has completed; before that it is queued or in progress."""
    return "completed" if run["conclusion"] else str(run["status"])


@dataclass(frozen=True)
class Operation:
    id: str
    method: str
    template: str
    pattern: re.Pattern[str]
    query: Mapping[str, Any]
    body: Any
    body_required: bool
    responses: Mapping[str, Any]


class Contract:
    """The vendored fragment of GitHub's published API description, as validators."""

    def __init__(self) -> None:
        raw = json.loads(FRAGMENT.read_text())
        self.source = {key: raw[key] for key in ("source", "file", "commit", "version")}
        self._components = _json_schema(raw["components"])
        self._validators: dict[str, Any] = {}
        self.operations: list[Operation] = []
        for template, methods in raw["paths"].items():
            # A ref, a branch or a file path may hold slashes; no other path parameter does.
            pattern = re.sub(
                r"\{(\w+)\}",
                lambda m: (
                    f"(?P<{m[1]}>.+)"
                    if m[1] in ("ref", "branch", "basehead", "path")
                    else f"(?P<{m[1]}>[^/]+)"
                ),
                template,
            )
            for method, operation in methods.items():
                self.operations.append(
                    Operation(
                        id=operation["operationId"],
                        method=method.upper(),
                        template=template,
                        pattern=re.compile(pattern),
                        query={
                            p["name"]: p["schema"]
                            for p in operation["parameters"]
                            if p["in"] == "query"
                        },
                        body=operation["requestBody"],
                        body_required=operation["requestBodyRequired"],
                        responses=operation["responses"],
                    )
                )

    def find(self, method: str, path: str) -> tuple[Operation, dict[str, str]] | None:
        for operation in self.operations:
            matched = operation.pattern.fullmatch(path)
            if matched and operation.method == method:
                return operation, matched.groupdict()
        return None

    def operation(self, operation_id: str) -> Operation:
        return next(each for each in self.operations if each.id == operation_id)

    def errors(self, schema: Any, value: Any) -> list[str]:
        """How `value` fails the published `schema`; empty when it matches."""
        key = json.dumps(schema, sort_keys=True)
        validator = self._validators.get(key)
        if validator is None:  # one per schema: its references are resolved once
            document = {**_json_schema(schema), "components": self._components}
            validator = self._validators[key] = Draft4Validator(document)
        return sorted(
            f"{'/'.join(str(p) for p in error.absolute_path) or '.'}: {error.message}"
            for error in validator.iter_errors(value)
        )

    def request_errors(
        self, operation: Operation, query: Mapping[str, str], body: Any
    ) -> list[str]:
        """How a request departs from what the description documents for the operation."""
        found = [
            f"undocumented query parameter {name}" for name in query if name not in operation.query
        ]
        for name, value in query.items():
            schema = operation.query.get(name, {})
            typed: Any = value
            if schema.get("type") == "integer" and value.isdigit():
                typed = int(value)
            elif schema.get("type") == "boolean" and value in ("true", "false"):
                typed = value == "true"
            found += [f"query {name} {e}" for e in self.errors(schema, typed)]
        if body is None and operation.body_required:
            found.append("no body where one is required")
        if body is not None:
            if operation.body is None:
                return [*found, "a body where none is documented"]
            known = operation.body.get("properties", {})
            if isinstance(body, dict):
                found += [f"undocumented body field {name}" for name in body if name not in known]
            found += [f"body {e}" for e in self.errors(operation.body, body)]
        return found

    def response_errors(self, operation: Operation, status: int, payload: Any) -> list[str]:
        """How a reply departs from the documented response of the operation and status."""
        if str(status) not in operation.responses:
            if status not in GENERAL:
                return [f"status {status} is not documented"]
            schema: Any = {"$ref": "#/components/schemas/basic-error"}
        else:
            schema = operation.responses[str(status)]
        if schema is None:
            if status < 400:
                return [] if payload is None else ["a body where none is documented"]
            schema = {"$ref": "#/components/schemas/basic-error"}
        return self.errors(schema, payload)


_SHARED: list[Contract] = []


def shared_contract() -> Contract:
    """The one `Contract` of this process: it is read-only once made, and reading the vendored
    description and resolving its schemas again for every fake is most of a short test's time."""
    if not _SHARED:
        _SHARED.append(Contract())
    return _SHARED[0]


class Refused(Exception):
    def __init__(self, status: int, message: str, errors: tuple[dict[str, Any], ...] = ()) -> None:
        super().__init__(message)
        self.status, self.message, self.errors = status, message, errors


@dataclass
class FakePull:
    number: int
    branch: str
    base: str
    title: str
    head: str
    synced: str  # the base commit the branch is up to date with
    open: bool = True
    merged: bool = False
    merge_sha: str | None = None
    conflict: bool = False
    computing: int = 0  # how many more reads answer "mergeability not known yet"
    draft: bool = False
    blocked: bool = False  # GitHub blocks the merge for a reason that is not a check
    pending: bool = False  # an update of the branch was accepted and has not landed yet
    merges: int = 0  # merge calls GitHub carried out
    # The merge queue (GraphQL): the merge group commit while the pull request is in its base's
    # queue, the entry's state, and each removal from the queue, as (the head then, the commit
    # GitHub's event names as `beforeCommit`, reason).
    queued: str | None = None
    queue_state: str = "QUEUED"
    removed: list[tuple[str, str, str]] = field(default_factory=list)
    updates: int = 0  # update-branch calls GitHub carried out
    comments: list[str] = field(default_factory=list)  # the bodies of its comments, in order
    # Who wrote a comment that is not the App's own, by its place in `comments`.
    commenters: dict[int, str] = field(default_factory=dict)


@dataclass
class FakeRepo:
    full_name: str
    refs: dict[str, str]
    commits: dict[str, list[str]] = field(default_factory=dict)  # a commit's parents
    signed: set[str] = field(default_factory=set)  # the commits GitHub made and signed
    messages: dict[str, str] = field(default_factory=dict)  # a commit's message, when set
    methods: set[str] = field(default_factory=lambda: {"merge", "squash", "rebase"})
    required: dict[str, list[str]] = field(default_factory=dict)
    # The App a required check must come from, by its name (none: any source).
    required_apps: dict[str, int] = field(default_factory=dict)
    strict: set[str] = field(default_factory=set)
    queue: set[str] = field(default_factory=set)  # branches that require a merge queue
    pulls: list[FakePull] = field(default_factory=list)
    runs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Actions: the workflows GitHub lists, the files on the default branch, the workflow runs.
    workflows: list[dict[str, Any]] = field(default_factory=list)
    files: set[str] = field(default_factory=set)
    # Files at a commit, by (commit, path): what the contents API serves at that ref.
    texts: dict[tuple[str, str], bytes] = field(default_factory=dict)
    actions: list[dict[str, Any]] = field(default_factory=list)
    # The job ids GitHub was asked to re-run and took, in order, and the re-runs taken whose new
    # run has not been listed yet (`FakeGitHub.slow_reruns`): (commit, name).
    reruns: list[int] = field(default_factory=list)
    rerunning: list[tuple[str, str]] = field(default_factory=list)

    def pull_of(self, branch: str) -> FakePull:
        return [pull for pull in self.pulls if pull.branch == branch][-1]


@dataclass(frozen=True)
class Fault:
    """How the fake answers one request in place of serving it: `status` None drops the
    connection with no answer; otherwise that status, `headers`, and GitHub's error body
    carrying `message`."""

    status: int | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    message: str = "Injected by the test"


DROP = Fault()


@dataclass(frozen=True)
class Seen:
    """One request the fake received."""

    operation: str
    method: str
    path: str
    template: str
    query: Mapping[str, str]
    body: Any
    headers: Mapping[str, str]


class FakeGitHub:
    def __init__(
        self, app_id: str, public_key: rsa.RSAPublicKey, clock: Callable[[], float] = time.time
    ) -> None:
        self.contract = shared_contract()
        self.app_id, self._clock = app_id, clock
        # The Apps by id, and the one installed on each owner (unnamed: `app_id`'s): an App's
        # web token finds and mints only its own installations, as GitHub's does.
        self.apps: dict[str, rsa.RSAPublicKey] = {app_id: public_key}
        self.installed: dict[str, str] = {}
        self.minted_by: dict[str, str] = {}  # token -> the App that minted it
        self.url = "http://fake.invalid"
        self.repos: dict[str, FakeRepo] = {}
        self.granted: dict[str, dict[str, str]] = {}  # by owner: the installation's grant
        self.tokens: dict[str, tuple[set[str], dict[str, str], float]] = {}
        # Permissions a mint leaves out of the token it grants though they were asked and the
        # installation holds them: GitHub answers 201 with fewer permissions than asked, and
        # the token (and its reply's `permissions`) carries only what was granted.
        self.withheld: set[str] = set()
        self.revoked: set[str] = set()  # installation tokens revoked (refused from then on)
        self.revoke_refused: int | None = None  # a status every revocation is answered with
        # Operations whose next call is refused with a status, once (`refuse_once`).
        self._refuse_next: dict[str, int] = {}
        self.pushes: list[tuple[str, str]] = []  # (token, branch) of each push GitHub took
        self.requests: list[Seen] = []
        # GraphQL calls (outside the REST description): (operation, variables, status, reply).
        self.graphql: list[tuple[str, dict[str, Any], int, Any]] = []
        # GraphQL errors of the next enqueues GitHub takes, each answered as a partial reply:
        # the head enqueued, `enqueuePullRequest` answered, each erring field nulled as GitHub's
        # schema propagates it (`ENQUEUE_NULLABLE`: up to its nearest nullable field).
        self.partial_enqueues: list[list[dict[str, Any]]] = []
        # The next enqueue GitHub takes is answered only once the test sets `release` (`taken`
        # set when GitHub has taken it): its reply pending at the boundary, the head enqueued.
        self.held_enqueue: tuple[threading.Event, threading.Event] | None = None
        self._held = threading.local()
        # Set (closed): every request that arrives waits until the test sets the event, so a
        # held reply is handled before any later caller reads GitHub; `gated` counts them.
        self.gate: threading.Event | None = None
        self.gated = 0
        self.replies: list[tuple[str, int, Any]] = []
        self.violations: list[str] = []
        # Changes a reply before it is checked and sent: how a test makes the fake wrong.
        self.mutate: Callable[[str, Any], Any] | None = None
        # update-branch answers 202 and the head moves only when the test calls `land`.
        self.slow_updates = False
        # A job re-run answers 201 and its new (queued) run is listed only when the test calls
        # `rerun_listed`; until then the check-runs list still shows the run re-run.
        self.slow_reruns = False
        # The next reply says it is longer than it is, and the connection closes.
        self.truncate = False
        self.short_logs = False  # a download that ends before its Content-Length
        self.gone_logs: dict[int, int] = {}  # job id: the status its log is answered with
        self.bare_attempts: set[int] = set()  # job ids whose replies leave out `run_attempt`
        # The workflow each workflow run (`check`'s `workflow_run`) ran, as a job's reply names
        # it (`workflow_name`); a run not named here ran `CI`.
        self.workflow_names: dict[int, str] = {}
        # The workflow (its id, as a workflow run's reply names it: `workflow_id`) each such
        # workflow run ran; a run not named here ran the workflow its display name has, so two
        # workflows sharing a display name are told apart only by an entry here.
        self.workflow_ids: dict[int, int] = {}
        # Pages of a run attempt's job listing answered with a status in place of their jobs.
        self.failed_job_pages: dict[int, int] = {}
        # Runs as each request arrives, before it is served: someone acting between two calls.
        self.arriving: Callable[[Seen], None] | None = None
        # The shape of the installation tokens minted from then on: "legacy" (`ghs_` and 36
        # characters), "stateless" (`ghs_`, the App's id, `_` and a dotted web token, as
        # GitHub's newer ones are), or "opaque" (no shape a pattern knows: only a port that
        # remembers what it minted can tell it is a token).
        self.token_shape = "legacy"
        # Faults for the next requests (`fail_next`): a dropped connection, or a status with
        # headers, each answered in place of the request (which is still kept in `requests`).
        self._faults: list[tuple[str | None, Fault]] = []
        self._lock = threading.RLock()
        self._count = 0

    # What a test arranges.

    def commit(
        self, repo: FakeRepo, parents: list[str], sha: str | None = None, by_github: bool = False
    ) -> str:
        self._count += 1
        sha = sha or hashlib.sha1(str(self._count).encode()).hexdigest()
        repo.commits[sha] = parents
        if by_github:  # made and signed by GitHub itself (a branch update's merge)
            repo.signed.add(sha)
        return sha

    def repo(self, full_name: str, granted: Mapping[str, str] | None = None) -> FakeRepo:
        owner = full_name.split("/")[0]
        if granted is not None or owner not in self.granted:
            self.granted[owner] = dict(GRANTED if granted is None else granted)
        repo = self.repos[full_name] = FakeRepo(full_name, {})
        repo.refs["refs/heads/main"] = self.commit(repo, [])
        return repo

    def install(self, app_id: str, public_key: rsa.RSAPublicKey, owner: str) -> None:
        """Install another App on an owner, in place of the first App."""
        self.apps[app_id], self.installed[owner] = public_key, app_id

    def push(
        self,
        repo: FakeRepo,
        branch: str,
        parents: list[str] | None = None,
        sha: str | None = None,
    ) -> str:
        """A new commit on a branch (on its head, or on main's for a new branch, unless
        `parents` says otherwise); an open pull request of the branch gets it as its head.
        `sha` names the commit when the test has a real one (a worker pushed it to a git
        remote on disk, and the hosting side of GitHub is this fake)."""
        ref = f"refs/heads/{branch}"
        on = repo.refs.get(ref, repo.refs["refs/heads/main"])
        sha = repo.refs[ref] = self.commit(repo, [on] if parents is None else parents, sha)
        for pull in repo.pulls:
            if pull.open and pull.branch == branch:
                pull.head = sha
        return sha

    def push_with(self, token: str, repo: FakeRepo, branch: str) -> str:
        """A push of a new commit to a branch over git, authenticated with an installation
        token: GitHub refuses it (`Refused`) as it refuses an API call with that token (unknown,
        expired or revoked: 401; another repository: 404; no contents write: 403)."""
        with self._lock:
            repos, permissions = self._live(token)
            if repo.full_name not in repos:
                raise Refused(404, "Repository not found")
            if LEVELS.get(permissions.get("contents", ""), 0) < LEVELS["write"]:
                raise Refused(403, "Permission to push denied")
            self.pushes.append((token, branch))
            return self.push(repo, branch)

    def close(self, repo: FakeRepo, pull: FakePull, *, delete_branch: bool = False) -> None:
        """A person closes the pull request without merging it, and may delete its branch (the
        button GitHub offers once it is closed)."""
        assert pull.open, "only an open pull request is closed"
        pull.open = False
        if delete_branch:
            del repo.refs[f"refs/heads/{pull.branch}"]

    def reopen(self, repo: FakeRepo, pull: FakePull) -> None:
        """A person reopens a closed pull request. GitHub refuses that when it is merged, when
        its branch is gone, or when the branch has another open pull request."""
        assert not pull.open and not pull.merged
        assert f"refs/heads/{pull.branch}" in repo.refs
        assert not any(each.open and each.branch == pull.branch for each in repo.pulls)
        pull.open = True

    def land(self, repo: FakeRepo, pull: FakePull) -> str:
        """The branch update lands: a merge of the base into the branch becomes the head."""
        base = repo.refs[f"refs/heads/{pull.base}"]
        merge = self.commit(repo, [pull.head, base], by_github=True)
        pull.head = repo.refs[f"refs/heads/{pull.branch}"] = merge
        pull.synced, pull.pending = base, False
        return pull.head

    def require_queue(self, repo: FakeRepo, branch: str) -> None:
        """The branch's ruleset requires a merge queue: GitHub merges only through it."""
        repo.queue.add(branch)

    def queue_merges(self, repo: FakeRepo, pull: FakePull) -> str:
        """The queue merges the pull request's group: the base moves to it, the pull request
        is merged with it as its merge commit."""
        assert pull.queued is not None, "the pull request is not in the queue"
        pull.merge_sha = repo.refs[f"refs/heads/{pull.base}"] = pull.queued
        pull.merged, pull.open, pull.queued = True, False, None
        return pull.merge_sha

    def eject(self, repo: FakeRepo, pull: FakePull, reason: str, *, names: str = "group") -> None:
        """The queue removes the pull request (a failed merge_group check, a conflict, or a
        person's dequeue). Its timeline event's `beforeCommit` is the merge group's commit, as
        GitHub can give it (`names="head"`: the head)."""
        assert pull.queued is not None, "the pull request is not in the queue"
        pull.removed.append((pull.head, pull.queued if names == "group" else pull.head, reason))
        pull.queued = None

    def protect(
        self, repo: FakeRepo, branch: str, contexts: list[str], strict: bool = False
    ) -> None:
        repo.required[branch] = contexts
        if strict:
            repo.strict.add(branch)

    def check(
        self,
        repo: FakeRepo,
        sha: str,
        name: str,
        conclusion: str | None = "success",
        *,
        again: bool = False,
        listed_first: bool = False,
        output: Mapping[str, str | None] | None = None,
        log: bytes | None = None,
        steps: Sequence[tuple[str, str | None]] = (),
        took: int = 0,
        queued: bool = False,
        workflow_run: int | None = None,
        attempt: int = 1,
    ) -> None:
        """A check run reports on a commit; with no conclusion it is still in progress (or
        `queued`: not started).
        `took` is the seconds it ran: it started that long before it completed.
        `output` is the run's output (title, summary), `log` the log of its job, `steps` its
        job's steps (name, conclusion); the run's `id` is the job id they are read by.
        `workflow_run` is the id of the workflow run (`workflow_run`) its job was part of, and
        `attempt` that run's attempt.

        It replaces the runs of that name unless `again`: then it is a later run beside them,
        listed after them, or before them when `listed_first`.
        """
        self._count += 1
        run = {
            "id": 5000 + self._count,
            "output": output,
            "log": log,
            "steps": list(steps),
            "run_id": workflow_run,
            "attempt": attempt,
            "name": name,
            "status": "completed" if conclusion else ("queued" if queued else "in_progress"),
            "conclusion": conclusion,
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(1_767_225_600 + self._count)),
            "started": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(1_767_225_600 + self._count - took)
            ),
        }
        runs = [each for each in repo.runs.get(sha, []) if again or each["name"] != name]
        repo.runs[sha] = [run, *runs] if listed_first else [*runs, run]

    def rerun_listed(self, repo: FakeRepo) -> None:
        """The re-runs taken under `slow_reruns` are listed: each a queued run of its check."""
        for sha, name in repo.rerunning:
            self.check(repo, sha, name, None, queued=True)
        repo.rerunning.clear()

    def workflow(
        self,
        repo: FakeRepo,
        path: str,
        name: str = "",
        state: str = "active",
    ) -> dict[str, Any]:
        """A workflow GitHub lists, with its file on the default branch."""
        self._count += 1
        found = {"id": 900 + self._count, "name": name or path.rsplit("/", 1)[-1], "path": path}
        repo.workflows.append({**found, "state": state})
        repo.files.add(path)
        return found

    def delete_file(self, repo: FakeRepo, path: str) -> None:
        """The workflow file leaves the default branch; GitHub keeps listing the workflow."""
        repo.files.discard(path)

    def workflow_run(
        self,
        repo: FakeRepo,
        workflow: Mapping[str, Any],
        conclusion: str | None,
        *,
        event: str = "push",
        branch: str = "main",
        at: str | None = None,
        head: str | None = None,
        attempt: int = 1,
    ) -> int:
        """A run of a workflow; with no conclusion it is still in progress. `at` is when it
        was created (default: one second after the one made before it); `head` the commit it
        ran on (default: the branch's head); `attempt` its latest attempt."""
        self._count += 1
        identifier = 50_000 + self._count
        run = {
            "id": identifier,
            "workflow": dict(workflow),
            "conclusion": conclusion,
            "event": event,
            "branch": branch,
            "head": head or repo.refs.get(f"refs/heads/{branch}", "0" * 40),
            "at": at
            or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(1_767_225_600 + self._count)),
            "status": "in_progress",  # until it has a conclusion (`_status`)
            "attempt": attempt,
        }
        repo.actions.append(run)
        return identifier

    def verify(self) -> None:
        assert not self.violations, self.violations

    def minted(self) -> list[str]:
        return list(self.tokens)

    def download(self, job_id: str) -> bytes:
        """The log at the download URL of a job."""
        runs = [run for each in self.repos.values() for r in each.runs.values() for run in r]
        return bytes(next(run["log"] for run in runs if str(run["id"]) == job_id))

    def fail_next(self, *faults: Fault, operation: str | None = None) -> None:
        """Answer the next requests (of `operation`, its operationId, when given) with
        `faults`, one each, in order: `DROP` closes the connection with no answer,
        `Fault(502)` or `Fault(429, {"x-ratelimit-remaining": "0", ...})` answers that."""
        with self._lock:
            self._faults += [(operation, fault) for fault in faults]

    def faulted(self) -> int:
        """How many faults are still to be answered."""
        return len(self._faults)

    def _fault(self, operation: str) -> Fault | None:
        for index, (wanted, fault) in enumerate(self._faults):
            if wanted is None or wanted == operation:
                del self._faults[index]
                return fault
        return None

    def respond(
        self, method: str, target: str, headers: Mapping[str, str], raw: bytes
    ) -> tuple[int | None, Any, Mapping[str, str]]:
        """`handle`, with a fault of `fail_next` in place of the reply when one is due: the
        status (None: drop the connection), the payload, and headers to send."""
        with self._lock:
            before = len(self.requests)
            status, payload = self.handle(method, target, headers, raw, _faults=True)
            if len(self.requests) > before and isinstance(payload, Fault):
                fault = payload
                return fault.status, self._error(fault.message), fault.headers
            return status, payload, {}

    def seen(self, operation: str) -> list[Seen]:
        return [request for request in self.requests if request.operation == operation]

    # The API.

    def handle(
        self,
        method: str,
        target: str,
        headers: Mapping[str, str],
        raw: bytes,
        _faults: bool = False,
    ) -> tuple[int, Any]:
        with self._lock:
            split = urlsplit(target)
            path, query = unquote(split.path), dict(parse_qsl(split.query))
            if (method, path) == ("POST", "/graphql") and not split.query:
                return self._graphql(headers, raw)
            found = self.contract.find(method, path)
            if found is None:
                self.violations.append(f"undocumented call: {method} {path}")
                return 404, self._error("Not Found")
            operation, params = found
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = raw.decode(errors="replace")
            lowered = {name.lower(): value for name, value in headers.items()}
            self.requests.append(
                Seen(operation.id, method, path, operation.template, query, body, lowered)
            )
            if self.arriving is not None:
                self.arriving(self.requests[-1])
            if _faults:
                fault = self._fault(operation.id)
                if fault is not None:  # answered in place of the request: not served
                    return 0, fault
            problems = self.contract.request_errors(operation, query, body)
            if lowered.get("accept") != "application/vnd.github+json":
                problems.append("no Accept: application/vnd.github+json")
            if not lowered.get("x-github-api-version"):
                problems.append("no X-GitHub-Api-Version")
            if problems:
                self.violations += [f"{operation.id}: {problem}" for problem in problems]
                status, payload = 422, self._error("; ".join(problems))
            else:
                try:
                    status, payload = self._serve(operation, params, lowered, query, body or {})
                except Refused as refused:
                    status, payload = refused.status, self._error(refused.message, refused.errors)
            if self.mutate is not None:
                payload = self.mutate(operation.id, payload)
            self.violations += [
                f"{operation.id} {status} reply: {problem}"
                for problem in self.contract.response_errors(operation, status, payload)
            ]
            self.replies.append((operation.id, status, payload))
            return status, payload

    def _graphql(self, headers: Mapping[str, str], raw: bytes) -> tuple[int, Any]:
        """GitHub's GraphQL endpoint, for the two documents the merge queue uses: the pull
        request's queue (`repository.pullRequest`) and `enqueuePullRequest`. A document naming
        a field or argument outside GitHub's schema for them, or a variable of the wrong type,
        is a violation; GitHub's own refusals come back as `errors` with 200, as GitHub's do."""
        lowered = {name.lower(): value for name, value in headers.items()}
        scheme, _, credential = lowered.get("authorization", "").partition(" ")
        try:
            body = json.loads(raw)
            document, variables = body["query"], body.get("variables") or {}
            assert set(body) <= {"query", "variables", "operationName"}
            assert isinstance(document, str) and isinstance(variables, dict)
        except (ValueError, KeyError, AssertionError, TypeError):
            self.violations.append("graphql: body is not a GraphQL request")
            return 400, {"message": "Problems parsing JSON", "documentation_url": DOCS}
        words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", re.sub(r"\$\w+", "", document)))
        unknown = sorted(words - GRAPHQL_WORDS)
        if unknown:
            self.violations.append(f"graphql: not in GitHub's schema: {', '.join(unknown)}")
        kind = "mutation" if document.lstrip().startswith("mutation") else "query"
        typed = GRAPHQL_VARIABLES[kind]
        if set(variables) != set(typed) or any(
            not isinstance(variables[k], t) or isinstance(variables[k], bool)
            for k, t in typed.items()
        ):
            self.violations.append(f"graphql: {kind} variables {sorted(variables)}")

        def answer(status: int, reply: Any) -> tuple[int, Any]:
            self.graphql.append((kind, dict(variables), status, reply))
            return status, reply

        def refused(message: str, kind_: str = "UNPROCESSABLE") -> tuple[int, Any]:
            return answer(200, {"data": None, "errors": [{"type": kind_, "message": message}]})

        if scheme != "Bearer" or not credential:
            return answer(401, {"message": "Requires authentication", "documentation_url": DOCS})
        try:
            repos, permissions = self._live(credential)
        except Refused as error:
            return answer(error.status, self._error(error.message))
        if kind == "query":
            full = f"{variables.get('owner')}/{variables.get('name')}"
            repo = self.repos.get(full)
            if repo is None or full not in repos:
                return refused(
                    f"Could not resolve to a Repository with the name '{full}'.", "NOT_FOUND"
                )
            pull = next((p for p in repo.pulls if p.number == variables.get("number")), None)
            if pull is None:
                return refused("Could not resolve to a PullRequest.", "NOT_FOUND")
            return answer(
                200, {"data": {"repository": {"pullRequest": self._queue_of(repo, pull)}}}
            )
        found = [
            (repo, pull)
            for repo in self.repos.values()
            for pull in repo.pulls
            if f"PR_{pull.number}_{repo.full_name}" == variables.get("id")
        ]
        if not found or found[0][0].full_name not in repos:
            return refused("Could not resolve to a node with the global id.", "NOT_FOUND")
        repo, pull = found[0]
        if (
            LEVELS.get(permissions.get("contents", ""), 0) < 2
            or LEVELS.get(permissions.get("pull_requests", ""), 0) < 2
            or LEVELS.get(permissions.get("merge_queues", ""), 0) < 2
        ):
            return refused("Resource not accessible by integration", "FORBIDDEN")
        if pull.base not in repo.queue:
            return refused("Pull request is not in a branch that requires a merge queue")
        if pull.merged or not pull.open:
            return refused("Pull request is closed")
        if variables.get("head") != pull.head:
            return refused("Expected head oid does not match the pull request's head")
        if pull.queued is None:
            base = repo.refs[f"refs/heads/{pull.base}"]
            pull.queued, pull.queue_state = self.commit(repo, [base, pull.head]), "QUEUED"
        entry = self._queue_of(repo, pull)["mergeQueueEntry"]
        if self.held_enqueue is not None:  # taken; its reply waits (`_Handler`, lock released)
            self._held.hold, self.held_enqueue = self.held_enqueue, None
        data: dict[str, Any] = {"enqueuePullRequest": {"mergeQueueEntry": entry}}
        if self.partial_enqueues:
            errors = self.partial_enqueues.pop(0)
            for erred in errors:
                _null_propagated(data, list(erred.get("path") or []))
            return answer(200, {"data": data, "errors": errors})
        return answer(200, {"data": data})

    def held(self) -> tuple[threading.Event, threading.Event] | None:
        """The hold (taken, release) on the reply this thread is answering, once: cleared."""
        hold = getattr(self._held, "hold", None)
        self._held.hold = None
        return hold

    def _queue_of(self, repo: FakeRepo, pull: FakePull) -> dict[str, Any]:
        """The pull request's queue, as GitHub's GraphQL gives it: its timeline names each head
        it had (a PullRequestCommit) and each removal from the queue, in order."""
        entry = None
        if pull.queued is not None:
            entry = {"state": pull.queue_state, "headCommit": {"oid": pull.queued}}
        nodes: list[dict[str, Any]] = []
        last = None
        for head, before, reason in pull.removed:
            if head != last:
                nodes.append({"__typename": "PullRequestCommit", "commit": {"oid": head}})
                last = head
            nodes.append(
                {
                    "__typename": "RemovedFromMergeQueueEvent",
                    "reason": reason,
                    "beforeCommit": {"oid": before},
                }
            )
        if pull.head != last:
            nodes.append({"__typename": "PullRequestCommit", "commit": {"oid": pull.head}})
        return {
            "id": f"PR_{pull.number}_{repo.full_name}",
            "isMergeQueueEnabled": pull.base in repo.queue,
            "merged": pull.merged,
            "headRefOid": pull.head,
            "mergeCommit": {"oid": pull.merge_sha} if pull.merged else None,
            "mergeQueueEntry": entry,
            "timelineItems": {"nodes": nodes[-100:]},
        }

    def _error(self, message: str, errors: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
        """GitHub's error body; a validation error also says which field and why (`errors`)."""
        return {
            "message": message,
            "documentation_url": DOCS,
            **({"errors": [*errors]} if errors else {}),
        }

    def _serve(
        self,
        operation: Operation,
        params: dict[str, str],
        headers: Mapping[str, str],
        query: Mapping[str, str],
        body: dict[str, Any],
    ) -> tuple[int, Any]:
        scheme, _, credential = headers.get("authorization", "").partition(" ")
        if scheme not in ("Bearer", "token") or not credential:
            raise Refused(401, "Requires authentication")
        if operation.id == REVOKE:
            # Authenticated with the installation token itself; once revoked it is refused on
            # every call, this one too (401), as GitHub refuses it.
            if self.revoke_refused is not None:
                raise Refused(self.revoke_refused, "Revocation refused")
            self._live(credential)
            self.revoked.add(credential)
            return 204, None
        if operation.id in APP_OPERATIONS:
            app = self._app(credential)
            if operation.id == "apps/get-repo-installation":
                self._repo(params)
                if self.installed.get(params["owner"], self.app_id) != app:
                    raise Refused(404, "Not Found")
                return 200, self._installation(params["owner"])
            return self._mint(app, int(params["installation_id"]), body)
        repo = self._repo(params)
        repos, permissions = self._live(credential)
        if repo.full_name not in repos:
            raise Refused(404, "Not Found")
        permission, level = NEEDS[operation.id]
        if (
            permission != "metadata"
            and LEVELS.get(permissions.get(permission, ""), 0) < LEVELS[level]
        ):
            raise Refused(403, "Resource not accessible by integration")
        if operation.id in ALSO_NEEDS:
            (permission, level), error = ALSO_NEEDS[operation.id]
            if LEVELS.get(permissions.get(permission, ""), 0) < LEVELS[level]:
                raise Refused(422, "Validation Failed", (error,))
        if operation.id in self._refuse_next:  # refused once, as a passing GitHub error is
            raise Refused(self._refuse_next.pop(operation.id), "Refused once by the test")
        handler: Callable[..., tuple[int, Any]] = getattr(
            self, "_" + re.sub(r"\W", "_", operation.id)
        )
        return handler(repo, params, query, body)

    def refuse_once(self, operation: str, status: int) -> Callable[[], bool]:
        """Refuse the next call of `operation` (its operationId) with `status`; the callable
        says whether that refusal has been answered."""
        self._refuse_next[operation] = status
        return lambda: operation not in self._refuse_next

    def _live(self, token: str) -> tuple[set[str], dict[str, str]]:
        """The repositories and permissions of a live installation token; 401 for one that is
        unknown, expired or revoked."""
        repos, permissions, expires = self.tokens.get(token, (set(), {}, 0.0))
        if expires <= self._clock() or token in self.revoked:
            raise Refused(401, "Bad credentials")
        return repos, permissions

    def _app(self, token: str) -> str:
        """The App of a JSON web token; refuse one GitHub would refuse."""
        app = ""
        try:
            signed, _, signature = token.rpartition(".")
            header, claims = (
                json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
                for part in signed.split(".")
            )
            app = str(claims["iss"])
            self.apps[app].verify(
                base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
                signed.encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            now = self._clock()
            good = header["alg"] == "RS256" and claims["iat"] <= now < claims["exp"] <= now + 600
        except (ValueError, KeyError, TypeError, InvalidSignature):
            good = False
        if not good:
            raise Refused(401, "A JSON web token could not be decoded")
        return app

    def _repo(self, params: Mapping[str, str]) -> FakeRepo:
        repo = self.repos.get(f"{params['owner']}/{params['repo']}")
        if repo is None:
            raise Refused(404, "Not Found")
        return repo

    def _installation_id(self, owner: str) -> int:
        return 7000 + sorted(self.granted).index(owner)

    def _mint(self, app: str, installation: int, body: dict[str, Any]) -> tuple[int, Any]:
        owner = next((o for o in self.granted if self._installation_id(o) == installation), None)
        if owner is None or self.installed.get(owner, self.app_id) != app:
            raise Refused(404, "Not Found")
        granted = self.granted[owner]
        mine = {name for name in self.repos if name.split("/")[0] == owner}
        names = (
            {f"{owner}/{name}" for name in body["repositories"]} if "repositories" in body else mine
        )
        if not names <= mine:
            raise Refused(422, "There is at least one repository that does not exist")
        asked: dict[str, str] = body.get("permissions", granted)
        if any(
            LEVELS[level] > LEVELS.get(granted.get(name, ""), 0) for name, level in asked.items()
        ):
            raise Refused(422, "The permissions requested are not granted to this installation.")
        seed = hashlib.sha256(f"token {len(self.tokens)}".encode())
        if self.token_shape == "stateless":
            parts = (b'{"alg":"RS256","typ":"JWT"}', b'{"iid":%d}' % installation, seed.digest())
            value = f"ghs_{app}_" + ".".join(
                base64.urlsafe_b64encode(part).rstrip(b"=").decode() for part in parts
            )
        elif self.token_shape == "opaque":
            value = "tok" + seed.hexdigest()[:40]
        else:
            value = "ghs_" + seed.hexdigest()[:36]
        expires = self._clock() + 3600
        given = {name: level for name, level in asked.items() if name not in self.withheld}
        self.tokens[value] = (names, given, expires)
        self.minted_by[value] = app
        return 201, {
            "token": value,
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires)),
            "permissions": dict(given),
            "repository_selection": "selected" if "repositories" in body else "all",
            "repositories": [self._repository(name) for name in sorted(names)],
        }

    def _pulls_list(self, repo: FakeRepo, params: Any, query: Mapping[str, str], body: Any) -> Any:
        state = query.get("state", "open")
        owner, _, branch = query.get("head", "").partition(":")
        return 200, [
            self._pull(repo, pull, full=False)
            for pull in repo.pulls
            if state in ("all", "open" if pull.open else "closed")
            and (
                not query.get("head")
                or (owner, branch) == (repo.full_name.split("/")[0], pull.branch)
            )
        ]

    def _pulls_get(self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: Any) -> Any:
        return 200, self._pull(repo, self._find(repo, params), full=True)

    def _pulls_create(self, repo: FakeRepo, params: Any, query: Any, body: dict[str, Any]) -> Any:
        head = repo.refs.get(f"refs/heads/{body['head']}")
        base = repo.refs.get(f"refs/heads/{body['base']}")
        if head is None or base is None:
            raise Refused(422, "Validation Failed")
        if any(pull.open and pull.branch == body["head"] for pull in repo.pulls):
            raise Refused(422, "A pull request already exists for this branch")
        pull = FakePull(
            len(repo.pulls) + 1, body["head"], body["base"], body.get("title", ""), head, base
        )
        repo.pulls.append(pull)
        return 201, self._pull(repo, pull, full=True)

    def _pulls_update(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: dict[str, Any]
    ) -> Any:
        """Only a state change is modelled: closing a merged pull request is refused, as
        GitHub refuses it; reopening one whose branch is gone is refused too."""
        pull = self._find(repo, params)
        if set(body) - {"state"}:
            raise Refused(422, "only state is modelled by this fake")
        if body.get("state") == "closed":
            if pull.merged:
                raise Refused(422, "Validation Failed")
            pull.open = False
        elif body.get("state") == "open" and not pull.merged:
            pull.open = True
        return 200, self._pull(repo, pull, full=True)

    def _issues_create_comment(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: dict[str, Any]
    ) -> Any:
        """A comment on a pull request (an issue number that is one); 404 for any other."""
        pull = self._find(repo, {**params, "pull_number": params["issue_number"]})
        pull.comments.append(str(body["body"]))
        return 201, self._comment(repo, pull, len(pull.comments) - 1)

    def _issues_update_comment(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: dict[str, Any]
    ) -> Any:
        """The comment of an id, on whichever pull request it is; 404 for an unknown one."""
        number, place = divmod(int(params["comment_id"]), 1000)
        pull = self._find(repo, {**params, "pull_number": str(number)})
        if not 0 < place <= len(pull.comments):
            raise Refused(404, "Not Found")
        pull.comments[place - 1] = str(body["body"])
        return 200, self._comment(repo, pull, place - 1)

    def _issues_list_comments(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: Any
    ) -> Any:
        pull = self._find(repo, {**params, "pull_number": params["issue_number"]})
        size, page = int(query.get("per_page", 30)), int(query.get("page", 1))
        places = range(len(pull.comments))[(page - 1) * size : page * size]
        return 200, [self._comment(repo, pull, place) for place in places]

    def _comment(self, repo: FakeRepo, pull: FakePull, place: int) -> dict[str, Any]:
        """A comment as GitHub shows it; its id names its pull request and its place there."""
        n = pull.number * 1000 + place + 1
        url = f"{self.url}/repos/{repo.full_name}/issues"
        return {
            "id": n,
            "node_id": f"IC_{n}",
            "url": f"{url}/comments/{n}",
            "html_url": f"https://github.com/{repo.full_name}/pull/{pull.number}#issuecomment-{n}",
            "issue_url": f"{url}/{pull.number}",
            "body": pull.comments[place],
            "user": {**self._user(pull.commenters.get(place, "sortyard[bot]")), "type": "Bot"},
            "created_at": "2026-12-08T00:00:00Z",
            "updated_at": "2026-12-08T00:00:00Z",
            "author_association": "NONE",
        }

    def _pulls_update_branch(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: dict[str, Any]
    ) -> Any:
        pull = self._find(repo, params)
        if body.get("expected_head_sha", pull.head) != pull.head:
            raise Refused(422, "expected head sha didn't match current head ref.")
        if pull.pending or pull.synced == repo.refs[f"refs/heads/{pull.base}"]:
            raise Refused(422, "There are no new commits on the base branch.")
        if pull.conflict:  # GitHub cannot merge the base into the branch
            raise Refused(422, "merge conflict between base and head")
        pull.pending = True
        pull.updates += 1
        if not self.slow_updates:
            self.land(repo, pull)
        url = f"{self.url}/repos/{repo.full_name}/pulls/{pull.number}"
        return 202, {"message": "Updating pull request branch.", "url": url}

    def _pulls_merge(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: dict[str, Any]
    ) -> Any:
        pull = self._find(repo, params)
        if pull.merged or not pull.open:
            raise Refused(405, "Pull Request is not mergeable")
        if pull.base in repo.queue:
            raise Refused(405, "Changes must be made through the merge queue")
        if body.get("sha", pull.head) != pull.head:
            raise Refused(409, "Head branch was modified. Review and try the merge again.")
        method = body.get("merge_method", "merge")
        if method not in repo.methods:
            raise Refused(405, f"{method.title()} merges are not allowed on this repository.")
        mergeable, state = self._mergeable(repo, pull, reading=False)
        if not mergeable or state != "clean":
            raise Refused(405, f"Pull Request is not mergeable ({state})")
        base = repo.refs[f"refs/heads/{pull.base}"]
        pull.merge_sha = repo.refs[f"refs/heads/{pull.base}"] = self.commit(repo, [base])
        pull.merged, pull.open = True, False
        pull.merges += 1
        return 200, {
            "sha": pull.merge_sha,
            "merged": True,
            "message": "Pull Request successfully merged",
        }

    def _repos_get_branch(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: Any
    ) -> Any:
        name = params["branch"]
        sha = repo.refs.get(f"refs/heads/{name}")
        if sha is None:
            raise Refused(404, "Branch not found")
        url = f"{self.url}/repos/{repo.full_name}"
        contexts = repo.required.get(name, [])
        return 200, {
            "name": name,
            "commit": self._commit(repo, sha),
            "_links": {"html": f"{url}/tree/{name}", "self": f"{url}/branches/{name}"},
            "protected": name in repo.required,
            "protection": {
                "enabled": name in repo.required,
                "required_status_checks": {
                    "enforcement_level": "non_admins" if contexts else "off",
                    "contexts": contexts,
                    "checks": [
                        {"context": context, "app_id": repo.required_apps.get(context)}
                        for context in contexts
                    ],
                },
            },
            "protection_url": f"{url}/branches/{name}/protection",
        }

    def _checks_list_for_ref(
        self, repo: FakeRepo, params: Mapping[str, str], query: Mapping[str, str], body: Any
    ) -> Any:
        sha, url = params["ref"], f"{self.url}/repos/{repo.full_name}"
        runs = [
            {
                "id": run["id"],
                "node_id": f"CR_{index}",
                "head_sha": sha,
                "name": run["name"],
                "url": f"{url}/check-runs/{index}",
                "html_url": None,
                "details_url": None,
                "status": run["status"],
                "conclusion": run["conclusion"],
                "started_at": run.get("started", run["at"]),
                "completed_at": run["at"] if run["conclusion"] else None,
                "external_id": None,
                # One workflow run is one check suite: its jobs share it.
                "check_suite": {"id": run.get("run_id") or 1},
                "output": {
                    "title": None,
                    "summary": None,
                    "text": None,
                    "annotations_count": 0,
                    "annotations_url": f"{url}/check-runs/{index}/annotations",
                    **(run["output"] or {}),
                },
                "app": None,
                "pull_requests": [],
            }
            for index, run in enumerate(repo.runs.get(sha, []), start=1)
        ]
        size, page = int(query.get("per_page", 30)), int(query.get("page", 1))
        return 200, {"total_count": len(runs), "check_runs": runs[(page - 1) * size : page * size]}

    def _git_get_commit(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: Any
    ) -> Any:
        sha, url = params["commit_sha"], f"{self.url}/repos/{repo.full_name}"
        if sha not in repo.commits:
            raise Refused(404, "Not Found")
        who = {"date": WHEN, "email": "bot@example.test", "name": "bot"}
        signed = sha in repo.signed
        github = {"date": WHEN, "email": "noreply@github.com", "name": "GitHub"}
        return 200, {
            "sha": sha,
            "node_id": f"C_{sha[:8]}",
            "url": f"{url}/git/commits/{sha}",
            "html_url": f"{url}/commit/{sha}",
            "author": who,
            "committer": github if signed else who,
            "tree": {"sha": sha, "url": f"{url}/git/trees/{sha}"},
            "message": "a change",
            "parents": self._commit(repo, sha)["parents"],
            "verification": {
                "verified": signed,
                "reason": "valid" if signed else "unsigned",
                "signature": "-----BEGIN PGP SIGNATURE-----" if signed else None,
                "payload": "tree" if signed else None,
                "verified_at": WHEN if signed else None,
            },
        }

    def _repos_compare_commits(
        self, repo: FakeRepo, params: Mapping[str, str], query: Mapping[str, str], body: Any
    ) -> Any:
        names = params["basehead"].split("...")
        shas = [repo.refs.get(f"refs/heads/{name}", name) for name in names]
        if len(shas) != 2 or any(sha not in repo.commits for sha in shas):
            raise Refused(404, "Not Found")
        base, head = (self._ancestry(repo, sha) for sha in shas)
        ahead, behind = [sha for sha in head if sha not in base], base.keys() - head.keys()
        status = ("ahead" if ahead else "identical") if not behind else "behind"
        url = f"{self.url}/repos/{repo.full_name}/compare/{params['basehead']}"
        # The newest commit both have: `head` is listed nearest first.
        common = next((sha for sha in head if sha in base), shas[0])
        return 200, {
            "url": url,
            "html_url": url,
            "permalink_url": url,
            "diff_url": f"{url}.diff",
            "patch_url": f"{url}.patch",
            "base_commit": self._commit(repo, shas[0]),
            "merge_base_commit": self._commit(repo, common),
            "status": "diverged" if ahead and behind else status,
            "ahead_by": len(ahead),
            "behind_by": len(behind),
            "total_commits": len(ahead),
            # Oldest first, as GitHub lists them. Unpaged, at most 250; paged (`per_page`,
            # `page`), every commit of the comparison, a page at a time.
            "commits": [
                self._commit(repo, sha)
                for sha in (
                    ahead[::-1] if "page" in query or "per_page" in query else ahead[::-1][:250]
                )[(int(query.get("page", 1)) - 1) * int(query.get("per_page", 250)) :][
                    : int(query.get("per_page", 250))
                ]
            ],
        }

    def _ancestry(self, repo: FakeRepo, sha: str) -> dict[str, None]:
        """The commit and everything it descends from, nearest first."""
        found: dict[str, None] = {}
        queue = [sha]
        while queue:
            each = queue.pop(0)
            if each not in found:
                found[each] = None
                queue += repo.commits[each]
        return found

    def _commit(self, repo: FakeRepo, sha: str) -> dict[str, Any]:
        url = f"{self.url}/repos/{repo.full_name}"
        return {
            "url": f"{url}/commits/{sha}",
            "sha": sha,
            "node_id": f"C_{sha[:8]}",
            "html_url": f"{url}/commit/{sha}",
            "comments_url": f"{url}/commits/{sha}/comments",
            "commit": {
                "author": None,
                "committer": None,
                "comment_count": 0,
                "message": repo.messages.get(sha, "a change"),
                "tree": {"sha": sha, "url": f"{url}/git/trees/{sha}"},
                "url": f"{url}/git/commits/{sha}",
            },
            "author": None,
            "committer": None,
            "parents": [
                {
                    "sha": parent,
                    "url": f"{url}/commits/{parent}",
                    "html_url": f"{url}/commit/{parent}",
                }
                for parent in repo.commits[sha]
            ],
        }

    def _repos_get(self, repo: FakeRepo, params: Any, query: Any, body: Any) -> Any:
        found = self._repository(repo.full_name)
        return 200, {**found, "has_discussions": False, "network_count": 0, "subscribers_count": 0}

    def _repos_get_content(
        self, repo: FakeRepo, params: Mapping[str, str], query: Mapping[str, str], body: Any
    ) -> Any:
        """A directory of the default branch: the files directly in it; or a file at a commit
        (`FakeRepo.texts`), with its content."""
        text = repo.texts.get((query.get("ref", ""), params["path"]))
        if text is not None:
            url = f"{self.url}/repos/{repo.full_name}/contents/{params['path']}"
            return 200, {
                "type": "file",
                "encoding": "base64",
                "size": len(text),
                "name": params["path"].rsplit("/", 1)[-1],
                "path": params["path"],
                "content": base64.b64encode(text).decode(),
                "sha": hashlib.sha1(text).hexdigest(),
                "url": url,
                "git_url": None,
                "html_url": None,
                "download_url": None,
                "_links": {"git": None, "html": None, "self": url},
            }
        if query.get("ref", "main") != "main":
            raise Refused(404, "No commit found for the ref")
        directory = params["path"].strip("/")
        inside = sorted(f for f in repo.files if f.rsplit("/", 1)[0] == directory)
        if not inside:
            raise Refused(404, "Not Found")
        url = f"{self.url}/repos/{repo.full_name}/contents"
        return 200, [
            {
                "type": "file",
                "size": 1,
                "name": path.rsplit("/", 1)[1],
                "path": path,
                "sha": hashlib.sha1(path.encode()).hexdigest(),
                "url": f"{url}/{path}",
                "git_url": None,
                "html_url": None,
                "download_url": None,
                "_links": {"git": None, "html": None, "self": f"{url}/{path}"},
            }
            for path in inside
        ]

    def _actions_list_repo_workflows(
        self, repo: FakeRepo, params: Any, query: Mapping[str, str], body: Any
    ) -> Any:
        url = f"{self.url}/repos/{repo.full_name}/actions/workflows"
        listed = [
            {
                **each,
                "node_id": f"W_{each['id']}",
                "url": f"{url}/{each['id']}",
                "html_url": f"{url}/{each['id']}",
                "badge_url": f"{url}/{each['id']}/badge.svg",
                "created_at": WHEN,
                "updated_at": WHEN,
            }
            for each in repo.workflows
        ]
        size, page = int(query.get("per_page", 30)), int(query.get("page", 1))
        return 200, {
            "total_count": len(listed),
            "workflows": listed[(page - 1) * size : page * size],
        }

    def _actions_list_workflow_runs(
        self, repo: FakeRepo, params: Mapping[str, str], query: Mapping[str, str], body: Any
    ) -> Any:
        """Newest first, filtered as GitHub filters: branch, event, status (or conclusion)."""
        wanted = params["workflow_id"]
        runs = [
            run
            for run in repo.actions
            if wanted in (str(run["workflow"]["id"]), run["workflow"]["path"].rsplit("/", 1)[-1])
            and query.get("branch", run["branch"]) == run["branch"]
            and query.get("event", run["event"]) == run["event"]
            and query.get("head_sha", run["head"]) == run["head"]
            and (
                "status" not in query
                or query["status"] == _status(run)
                or query["status"] == run["conclusion"]
            )
        ]
        runs.sort(key=lambda run: (run["at"], run["id"]), reverse=True)
        size, page = int(query.get("per_page", 30)), int(query.get("page", 1))
        return 200, {
            "total_count": len(runs),
            "workflow_runs": [
                self._run(repo, run) for run in runs[(page - 1) * size : page * size]
            ],
        }

    def _actions_get_workflow_run(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: Any
    ) -> Any:
        """The workflow run of an id, as the listing gives it."""
        found = [run for run in repo.actions if str(run["id"]) == params["run_id"]]
        if found:
            return 200, self._run(repo, found[0])
        # A workflow run a check run was made in (`check`'s `workflow_run`): what its jobs ran.
        made = [
            (sha, r)
            for sha, each in repo.runs.items()
            for r in each
            if r["log"] is not None and str(r.get("run_id") or 9000) == params["run_id"]
        ]
        if not made:
            raise Refused(404, "Not Found")
        sha, first = made[0]
        workflow_run = int(first.get("run_id") or 9000)
        name = self.workflow_names.get(workflow_run, "CI")
        workflow = self.workflow_ids.get(workflow_run, zlib.crc32(name.encode()))
        made_run = {
            **{"id": workflow_run, "branch": None, "head": sha, "event": "pull_request"},
            **{"attempt": first.get("attempt") or 1, "at": first["at"]},
            **{"status": first["status"], "conclusion": first["conclusion"]},
            "workflow": {"id": workflow, "name": name, "path": f".github/workflows/{workflow}.yml"},
        }
        return 200, self._run(repo, made_run)

    def _actions_download_job_logs_for_workflow_run(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: Any
    ) -> Any:
        """A redirect to a download URL: the log is served there, and no credential goes."""
        runs = [run for each in repo.runs.values() for run in each]
        if not any(run["log"] is not None and str(run["id"]) == params["job_id"] for run in runs):
            raise Refused(404, "Not Found")
        if (gone := self.gone_logs.get(int(params["job_id"]))) is not None:
            raise Refused(gone, "Gone")
        return 302, None

    def _actions_get_job_for_workflow_run(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: Any
    ) -> Any:
        """The job a check run's id names, with its steps, as GitHub documents it."""
        found = [
            (sha, r)
            for sha, each in repo.runs.items()
            for r in each
            if r["log"] is not None and str(r["id"]) == params["job_id"]
        ]
        if not found:
            raise Refused(404, "Not Found")
        return 200, self._job(repo, *found[0])

    def _actions_list_jobs_for_workflow_run_attempt(
        self, repo: FakeRepo, params: Mapping[str, str], query: Mapping[str, str], body: Any
    ) -> Any:
        """The jobs of a workflow run's attempt: the check runs made with that `workflow_run`
        and `attempt`, whether or not GitHub has their logs. A run no check was given is not
        found (404)."""
        jobs = [
            self._job(repo, sha, run)
            for sha, each in repo.runs.items()
            for run in each
            if str(run.get("run_id")) == params["run_id"]
            and str(run.get("attempt") or 1) == params["attempt_number"]
        ]
        if not jobs and not any(str(r["id"]) == params["run_id"] for r in repo.actions):
            raise Refused(404, "Not Found")
        size, page = int(query.get("per_page", 30)), int(query.get("page", 1))
        if (failed := self.failed_job_pages.get(page)) is not None:
            raise Refused(failed, "Server Error")
        return 200, {"total_count": len(jobs), "jobs": jobs[(page - 1) * size : page * size]}

    def _job(self, repo: FakeRepo, sha: str, run: Mapping[str, Any]) -> dict[str, Any]:
        """A check run's job as GitHub documents it."""
        url = f"{API}/repos/{repo.full_name}/actions"
        workflow_run = run.get("run_id") or 9000
        steps = [
            {"name": name, "number": at + 1, "status": "completed", "conclusion": conclusion}
            for at, (name, conclusion) in enumerate(run["steps"])
        ]
        attempt = {} if run["id"] in self.bare_attempts else {"run_attempt": run["attempt"] or 1}
        return {
            **{"id": run["id"], "node_id": f"J_{run['id']}", "run_id": workflow_run},
            **attempt,
            "name": run["name"],
            **{"run_url": f"{url}/runs/{workflow_run}", "url": f"{url}/jobs/{run['id']}"},
            "html_url": None,
            **{"head_sha": sha, "workflow_name": self.workflow_names.get(workflow_run, "CI")},
            **{"head_branch": None, "labels": []},
            **{"status": run["status"], "conclusion": run["conclusion"], "steps": steps},
            **{"started_at": run["at"], "completed_at": run["at"], "created_at": run["at"]},
            "check_run_url": f"{API}/repos/{repo.full_name}/check-runs/{run['id']}",
            **{"runner_id": None, "runner_name": None},
            **{"runner_group_id": None, "runner_group_name": None},
        }

    def _actions_re_run_job_for_workflow_run(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: Any
    ) -> Any:
        """A job (a check run's id) re-run: a new run of its check, queued, takes its place in
        the list (at once, or at `rerun_listed` under `slow_reruns`). A job not yet completed
        is refused, as GitHub refuses it (403)."""
        found = [
            (sha, run)
            for sha, runs in repo.runs.items()
            for run in runs
            if str(run["id"]) == params["job_id"]
        ]
        if not found:
            raise Refused(404, "Not Found")
        sha, run = found[0]
        if run["status"] != "completed":
            raise Refused(403, "This job is already running and cannot be re-run")
        repo.reruns.append(run["id"])
        if self.slow_reruns:
            repo.rerunning.append((sha, run["name"]))
        else:
            self.check(repo, sha, run["name"], None, queued=True)
        return 201, {}

    def _git_list_matching_refs(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: Any
    ) -> Any:
        prefix = f"refs/{params['ref']}"
        return 200, [self._ref(repo, name) for name in sorted(repo.refs) if name.startswith(prefix)]

    def _git_create_ref(self, repo: FakeRepo, params: Any, query: Any, body: dict[str, Any]) -> Any:
        name, sha = body["ref"], body["sha"]
        if not name.startswith("refs/") or name.count("/") < 2 or sha not in repo.commits:
            raise Refused(422, "Reference update failed")
        if name in repo.refs:
            raise Refused(422, "Reference already exists")
        repo.refs[name] = sha
        return 201, self._ref(repo, name)

    def _git_delete_ref(
        self, repo: FakeRepo, params: Mapping[str, str], query: Any, body: Any
    ) -> Any:
        if repo.refs.pop(f"refs/{params['ref']}", None) is None:
            raise Refused(422, "Reference does not exist")
        return 204, None

    # The objects GitHub answers with.

    def _find(self, repo: FakeRepo, params: Mapping[str, str]) -> FakePull:
        for pull in repo.pulls:
            if str(pull.number) == params["pull_number"]:
                return pull
        raise Refused(404, "Not Found")

    def _mergeable(
        self, repo: FakeRepo, pull: FakePull, reading: bool = True
    ) -> tuple[bool | None, str]:
        if pull.merged or not pull.open:
            return None, "unknown"
        if reading and pull.computing:
            pull.computing -= 1
            return None, "unknown"
        if pull.conflict:
            return False, "dirty"
        if pull.base in repo.strict and pull.synced != repo.refs[f"refs/heads/{pull.base}"]:
            return True, "behind"
        if pull.draft:
            return True, "draft"
        latest = sorted(repo.runs.get(pull.head, []), key=lambda run: str(run["at"]))
        runs = {run["name"]: run["conclusion"] for run in latest}
        required = repo.required.get(pull.base, [])
        if pull.blocked or any(runs.get(name) != "success" for name in required):
            return True, "blocked"
        return True, "clean"

    def _run(self, repo: FakeRepo, run: Mapping[str, Any]) -> dict[str, Any]:
        url = f"{self.url}/repos/{repo.full_name}/actions/runs/{run['id']}"
        who = {"name": "bot", "email": "bot@example.test"}
        workflow = run["workflow"]
        return {
            "id": run["id"],
            "name": workflow["name"],
            "node_id": f"WR_{run['id']}",
            "head_branch": run["branch"],
            "head_sha": run["head"],
            "path": workflow["path"],
            "display_title": "a change",
            "run_number": run["id"] - 50_000,
            "run_attempt": run.get("attempt", 1),
            "event": run["event"],
            "status": _status(run),
            "conclusion": run["conclusion"],
            "workflow_id": workflow["id"],
            "url": url,
            "html_url": url,
            "created_at": run["at"],
            "updated_at": run["at"],
            "head_commit": {
                "id": run["head"],
                "tree_id": run["head"],
                "message": "a change",
                "timestamp": run["at"],
                "author": who,
                "committer": who,
            },
            "head_repository": self._repository(repo.full_name),
            "repository": self._repository(repo.full_name),
            "pull_requests": [],
            **{f"{name}_url": f"{url}/{name}" for name in ("jobs", "logs", "cancel", "rerun")},
            "check_suite_url": f"{url}/check-suite",
            "artifacts_url": f"{url}/artifacts",
            "workflow_url": f"{self.url}/repos/{repo.full_name}/actions/workflows/{workflow['id']}",
        }

    def _ref(self, repo: FakeRepo, name: str) -> dict[str, Any]:
        url, sha = f"{self.url}/repos/{repo.full_name}/git", repo.refs[name]
        return {
            "ref": name,
            "node_id": f"REF_{sha[:8]}",
            "url": f"{url}/{name}",
            "object": {"type": "commit", "sha": sha, "url": f"{url}/commits/{sha}"},
        }

    def _user(self, login: str) -> dict[str, Any]:
        url = f"{self.url}/users/{login}"
        urls = [
            "events",
            "followers",
            "following",
            "gists",
            "organizations",
            "received_events",
            "repos",
            "starred",
            "subscriptions",
        ]
        return {
            "login": login,
            "id": 1,
            "node_id": f"U_{login}",
            "avatar_url": f"{url}/avatar",
            "gravatar_id": None,
            "html_url": url,
            "site_admin": False,
            "type": "Organization",
            "url": url,
            **{f"{name}_url": f"{url}/{name}" for name in urls},
        }

    def _repository(self, full_name: str) -> dict[str, Any]:
        url = f"{self.url}/repos/{full_name}"
        urls = [
            "archive",
            "assignees",
            "blobs",
            "branches",
            "collaborators",
            "comments",
            "commits",
            "compare",
            "contents",
            "contributors",
            "deployments",
            "downloads",
            "events",
            "forks",
            "git_commits",
            "git_refs",
            "git_tags",
            "hooks",
            "issue_comment",
            "issue_events",
            "issues",
            "keys",
            "labels",
            "languages",
            "merges",
            "milestones",
            "notifications",
            "pulls",
            "releases",
            "stargazers",
            "statuses",
            "subscribers",
            "subscription",
            "tags",
            "teams",
            "trees",
            "clone",
            "git",
            "ssh",
            "svn",
        ]
        counts = "forks forks_count open_issues open_issues_count size stargazers_count watchers"
        flags = "fork private has_downloads has_issues has_projects has_wiki has_pages archived"
        return {
            "id": 1,
            "node_id": f"R_{full_name}",
            "name": full_name.split("/")[1],
            "full_name": full_name,
            "owner": self._user(full_name.split("/")[0]),
            "html_url": url,
            "url": url,
            "description": None,
            "homepage": None,
            "language": None,
            "mirror_url": None,
            "license": None,
            "default_branch": "main",
            "pushed_at": WHEN,
            "created_at": WHEN,
            "updated_at": WHEN,
            **{f"{name}_url": f"{url}/{name}" for name in urls},
            **dict.fromkeys([*counts.split(), "watchers_count"], 0),
            **dict.fromkeys([*flags.split(), "disabled"], False),
        }

    def _installation(self, owner: str) -> dict[str, Any]:
        identifier = self._installation_id(owner)
        url = f"{self.url}/app/installations/{identifier}"
        return {
            "id": identifier,
            "app_id": int(self.installed.get(owner, self.app_id)),
            "app_slug": "sortyard",
            "target_id": 1,
            "target_type": "Organization",
            "single_file_name": None,
            "repository_selection": "all",
            "access_tokens_url": f"{url}/access_tokens",
            "html_url": url,
            "repositories_url": f"{self.url}/installation/repositories",
            "events": [],
            "account": self._user(owner),
            "permissions": self.granted[owner],
            "created_at": WHEN,
            "updated_at": WHEN,
            "suspended_by": None,
            "suspended_at": None,
        }

    def _pull(self, repo: FakeRepo, pull: FakePull, full: bool) -> dict[str, Any]:
        owner = repo.full_name.split("/")[0]
        url = f"{self.url}/repos/{repo.full_name}/pulls/{pull.number}"
        links = "comments commits statuses html issue review_comments review_comment self"
        side = {"repo": self._repository(repo.full_name), "user": self._user(owner)}
        found: dict[str, Any] = {
            "id": pull.number,
            "node_id": f"PR_{pull.number}",
            "number": pull.number,
            "title": pull.title,
            "body": None,
            "state": "open" if pull.open else "closed",
            "locked": False,
            "user": self._user(owner),
            "labels": [],
            "milestone": None,
            "assignee": None,
            "head": {
                "label": f"{owner}:{pull.branch}",
                "ref": pull.branch,
                "sha": pull.head,
                **side,
            },
            "base": {
                "label": f"{owner}:{pull.base}",
                "ref": pull.base,
                "sha": repo.refs[f"refs/heads/{pull.base}"],
                **side,
            },
            "merge_commit_sha": pull.merge_sha,
            "created_at": WHEN,
            "updated_at": WHEN,
            "closed_at": None if pull.open else WHEN,
            "merged_at": WHEN if pull.merged else None,
            "draft": pull.draft,
            "author_association": "MEMBER",
            "auto_merge": None,
            "url": url,
            "html_url": url,
            "_links": {name: {"href": f"{url}/{name}"} for name in links.split()},
            **{
                f"{name}_url": f"{url}/{name}"
                for name in [
                    "comments",
                    "commits",
                    "diff",
                    "issue",
                    "patch",
                    "review_comment",
                    "review_comments",
                    "statuses",
                ]
            },
        }
        if full:
            mergeable, state = self._mergeable(repo, pull)
            found |= {
                "merged": pull.merged,
                "mergeable": mergeable,
                "mergeable_state": state,
                "merged_by": None,
                "maintainer_can_modify": False,
                **dict.fromkeys(
                    [
                        "additions",
                        "changed_files",
                        "comments",
                        "commits",
                        "deletions",
                        "review_comments",
                    ],
                    0,
                ),
            }
        return found


class _Handler(BaseHTTPRequestHandler):
    fake: FakeGitHub

    def _serve(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.startswith("/_logs/"):  # the download URL: a signed one, no credential
            if "Authorization" in self.headers:
                self.fake.violations.append("the log download carried the credential")
            status, data = 200, self.fake.download(self.path.rpartition("/")[2])
            extra: Mapping[str, str] = {}
        else:
            gate = self.fake.gate
            if gate is not None:  # GitHub answers no other request until the test opens it
                self.fake.gated += 1
                gate.wait(60)
            answer, payload, extra = self.fake.respond(
                self.command, self.path, dict(self.headers), raw
            )
            if answer is None:  # a dropped connection: no answer at all
                self.close_connection = True
                return
            status = answer
            data = b"" if payload is None else json.dumps(payload).encode()
            hold = self.fake.held()
            if hold is not None:  # GitHub took it; the reply is still on its way
                taken, release = hold
                taken.set()
                release.wait(60)
        self.send_response(status)
        for name, value in extra.items():
            self.send_header(name, value)
        if status == 302:
            self.send_header("Location", f"{self.fake.url}/_logs/{self.path.split('/')[-2]}")
        self.send_header("Content-Type", "application/json")
        cut, self.fake.truncate = self.fake.truncate, False
        cut = cut or (self.fake.short_logs and self.path.startswith("/_logs/"))
        self.send_header("Content-Length", str(len(data) + (64 if cut else 0)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

    def log_message(self, format: str, *args: Any) -> None:
        return


# The fields of `enqueuePullRequest`'s answer GitHub's schema makes nullable (by path, list
# indexes left out): the payload, its `mergeQueueEntry` and that entry's `headCommit`. An error
# in a non-null field (`state`, `oid`) nulls its nearest nullable parent; one in a nullable
# field nulls that field alone, its parents answered.
ENQUEUE_NULLABLE = {
    ("enqueuePullRequest",),
    ("enqueuePullRequest", "clientMutationId"),
    ("enqueuePullRequest", "mergeQueueEntry"),
    ("enqueuePullRequest", "mergeQueueEntry", "headCommit"),
}


def _null_propagated(data: dict[str, Any], path: list[Any]) -> None:
    """Null the field at `path` in `data`, or its nearest nullable parent (GraphQL's null
    propagation); a path naming no field (or none answered) nulls nothing below the root."""
    names = [p for p in path if isinstance(p, str)]
    while names and tuple(names) not in ENQUEUE_NULLABLE:
        names.pop()
    if not names:
        return
    node: Any = data
    for name in names[:-1]:
        node = node.get(name) if isinstance(node, dict) else None
    if isinstance(node, dict):
        node[names[-1]] = None


@contextmanager
def serving(fake: FakeGitHub) -> Iterator[str]:
    """Serve the fake over HTTP on a free local port; yields (and sets `fake.url` to) its URL."""
    handler = type("Handler", (_Handler,), {"fake": fake})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield fake.url
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
