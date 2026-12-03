"""The GitHub port, and the three things a lane runs on it (HARNESS-V3 sections 3.1, 3.3).

`GitHub` is the port: mint an installation token scoped to one repository with named
permissions, find and open the pull request of a branch, read the required checks of a base
branch and the check runs of a head commit, update a pull request branch, merge with the head
commit matched, read a commit's parents and whether a commit is on a branch, and list, create
and delete refs. `HttpGitHub` is the real client (standard library HTTP, the App's JSON web
token signed with `cryptography`: SY-DEC-008).

Built on the port:

- `CiAdapter`, the `ci-adapter` owner of `checking`: `green` when every check the head must
  pass has passed, `red` with the failing check names as the finding when one failed, nothing
  while one is pending or has not reported. Which checks: `Target.checks`. A red head behind its
  base is updated from it first, so a check whose cause is fixed there runs again; when GitHub
  refuses the update (nothing to update, a conflict) it is red (SY-V3-RED-FIXED-ON-BASE).
- `MergeAdapter`, the `merge-adapter` owner of `merging`. It merges a pull request whose head
  is the commit the review approved (`detail["head"]`), or that commit with only merges of the
  base branch on top, once that head is green by the ci-adapter's rule, and answers `merged`;
  it answers `merged` without merging again when it is already merged. A branch that is
  behind is updated at once. A head with other new commits answers `moved`. What cannot clear
  by itself (GitHub reports a conflict, the pull request is closed, a draft, missing, on
  another base, blocked, or refused by the merge call) answers `conflict` with a finding.
- `RepositoryProbe`, the preflight probe of a `repository` need: pushes and deletes a scratch
  ref with a token minted for that one repository, and for a repository declared with
  workflow-files asks for, and checks it was given, the workflows permission.

There is no webhook receiver, so everything is poll-shaped. An owner is called with the item
workflow's call and answers at once when GitHub already knows the result; otherwise it answers
nothing and the stay stays open. `observe` is the same look for a poller: it returns an
`Observation` whose `outcome` is none while the stay is open (`detail["waiting"]` says why) and
whose `reply()` is what to send with `send_outcome`. Both are safe to call twice for one
dispatch: nothing is remembered between calls, and the pull request of an item is found each
time by its branch name, `sortyard/<item id>`.

A token is never printed or returned in an error: `Token` hides its value from `repr`, and a
`GitHubError` carries only the status, the method, the path and GitHub's own message.
"""

from __future__ import annotations

import base64
import http.client
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, ClassVar, Protocol, TypeVar

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from sortyard.kernel.capabilities import REPOSITORY, Lane, Need
from sortyard.kernel.item import Payload
from sortyard.kernel.preflight import ProbeResult

API = "https://api.github.com"
API_VERSION = "2022-11-28"
CI_OWNER = "ci-adapter"
MERGE_OWNER = "merge-adapter"
UPDATE_BRANCH_ACTION = "update-branch"
RERUN_ACTION = "rerun-checks"  # what checking's limit passing hands its next look
RETRIGGER_ACTION = "retrigger-checks"  # what the wait on the provider asks once it is up
# Polled every half hour; an unanswered limit waits again (nothing says it is up): no decision.
DEPENDENCY_WAIT = {"need": "dependency:github-actions", "limit": "30m", "at_limit": "unavailable"}
# Check conclusions that count as passed; any other conclusion of a completed check failed.
PASSED = frozenset({"success", "neutral", "skipped"})
# The `mergeable_state` values GitHub gives a pull request it would merge now.
MERGEABLE_STATES = frozenset({"clean", "unstable", "has_hooks"})
SCRATCH_PREFIX = "refs/heads/sortyard-probe/"
CHECKS_FAILED = "checks failed: "
# What the adapters that update or merge a pull request ask for.
WRITES: Mapping[str, str] = {"contents": "write", "pull_requests": "write", "checks": "read"}
# How many merges of the base on top of the reviewed commit are followed before giving up.
BASE_MERGES = 10
_Read = TypeVar("_Read")
_Map = Mapping[str, Any] | None


def permissions_for(wanted: Mapping[str, str], workflow_files: bool) -> dict[str, str]:
    """The permissions to mint a token with: a token that writes contents in a repository the
    lane declares workflow files for asks for the workflows permission too."""
    more = workflow_files and wanted.get("contents") == "write"
    return {**wanted, **({"workflows": "write"} if more else {})}


class GitHubError(Exception):
    """GitHub refused a call or could not be reached. `status` is 0 when there was no answer.

    The message holds the status, the method, the path and GitHub's `message`; never a header,
    a request body or a response body, so never a token.
    """

    def __init__(self, status: int, method: str, path: str, message: str) -> None:
        super().__init__(f"GitHub answered {status} to {method} {path}: {message}")
        self.status, self.said = status, message


@dataclass(frozen=True)
class Token:
    """An installation token for one repository. The value is kept out of `repr`."""

    value: str = field(repr=False)
    expires_at: str
    permissions: Mapping[str, str]


@dataclass(frozen=True)
class Pull:
    """A pull request, as far as the adapters read it. `head` is the head commit."""

    number: int
    head: str
    base: str
    open: bool
    merged: bool
    mergeable: bool | None
    mergeable_state: str
    merge_sha: str | None
    closed: int = 0  # set by `find_pull`: the branch's pull requests closed unmerged


@dataclass(frozen=True)
class Check:
    """One check run of a commit."""

    name: str
    status: str
    conclusion: str | None
    at: str = ""  # when it completed, else when it started: the latest run of a name counts

    @property
    def done(self) -> bool:
        return self.status == "completed"

    @property
    def failed(self) -> bool:
        return self.done and self.conclusion not in PASSED


@dataclass(frozen=True)
class Ref:
    name: str  # fully qualified: refs/heads/main
    sha: str


class GitHub(Protocol):
    """What a lane asks of GitHub. `repository` is always `owner/name`."""

    def token(self, repository: str, permissions: Mapping[str, str]) -> Token:
        """A new installation token for that one repository with those permissions only."""

    def find_pull(self, token: Token, repository: str, branch: str) -> Pull | None:
        """The pull request of a branch of the repository: the open one, else the newest."""

    def open_pull(
        self, token: Token, repository: str, *, branch: str, base: str, title: str, body: str = ""
    ) -> Pull: ...

    def required_checks(self, token: Token, repository: str, branch: str) -> tuple[str, ...]:
        """The checks the branch's protection requires; none for an unprotected branch."""

    def checks(self, token: Token, repository: str, sha: str) -> tuple[Check, ...]: ...

    def update_branch(self, token: Token, repository: str, number: int, head: str) -> None:
        """Bring the pull request's branch up to date with its base, if its head is `head`."""

    def reopen(self, token: Token, repository: str, number: int) -> None: ...  # close, open again

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        """Merge the pull request if its head is `head`; the merge commit."""

    def parents(self, token: Token, repository: str, sha: str) -> tuple[str, ...]:
        """The parent commits of a commit, in order."""

    def on_branch(self, token: Token, repository: str, branch: str, sha: str) -> bool:
        """Whether the commit is the branch's head or an ancestor of it."""

    def refs(self, token: Token, repository: str, prefix: str) -> tuple[Ref, ...]:
        """The refs whose name starts with `refs/<prefix>`."""

    def create_ref(self, token: Token, repository: str, ref: str, sha: str) -> None: ...

    def delete_ref(self, token: Token, repository: str, ref: str) -> None: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error, not a place to send the Authorization header."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _pull(raw: Mapping[str, Any]) -> Pull:
    return Pull(
        number=raw["number"],
        head=raw["head"]["sha"],
        base=raw["base"]["ref"],
        open=raw["state"] == "open",
        merged=bool(raw.get("merged")),
        mergeable=raw.get("mergeable"),
        mergeable_state=str(raw.get("mergeable_state") or "unknown"),
        merge_sha=raw.get("merge_commit_sha"),
    )


class HttpGitHub:
    """The port over GitHub's REST API, as a GitHub App.

    `app_id` and `private_key` (the App's RSA key, PEM) sign a short-lived JSON web token; it is
    used only to find a repository's installation and mint that installation's tokens.
    """

    def __init__(
        self,
        app_id: str,
        private_key: bytes,
        *,
        base_url: str = API,
        timeout: float = 20.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        key = serialization.load_pem_private_key(private_key, password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("a GitHub App key is an RSA private key")
        if not base_url.startswith(("https://", "http://")):
            raise ValueError("base_url must be an http(s) URL")
        self._app_id, self._key, self._clock = app_id, key, clock
        self._base, self._timeout = base_url.rstrip("/"), timeout
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._installations: dict[str, int] = {}

    def _app_token(self) -> str:
        """The App's JSON web token (RS256), valid nine minutes; GitHub allows ten."""
        now = int(self._clock())
        claims = {"iat": now - 60, "exp": now + 480, "iss": self._app_id}
        parts = ({"alg": "RS256", "typ": "JWT"}, claims)
        signed = ".".join(_b64(json.dumps(p, separators=(",", ":")).encode()) for p in parts)
        signature = self._key.sign(signed.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signed}.{_b64(signature)}"

    def _call(
        self, method: str, path: str, bearer: str, body: _Map = None, query: _Map = None
    ) -> Any:
        path = urllib.parse.quote(path, safe="/")
        url = self._base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        request = urllib.request.Request(
            url,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {bearer}",
                "Content-Type": "application/json",
                "User-Agent": "sortyard",
                "X-GitHub-Api-Version": API_VERSION,
            },
        )
        # Every error is raised `from None`: the cause may hold the request or a reply body.
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            try:
                said = json.loads(error.read())["message"]
            except (ValueError, KeyError, TypeError):
                said = error.reason
            said = str(said).replace(bearer, "[credential]")[:300]
            raise GitHubError(error.code, method, path, said) from None
        except (OSError, http.client.HTTPException) as error:  # no answer, or a broken one
            raise GitHubError(0, method, path, f"no answer ({type(error).__name__})") from None
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            raise GitHubError(0, method, path, "the reply is not JSON") from None

    def _read(
        self, shape: Callable[[Any], _Read], method: str, path: str, token: Token, **more: Any
    ) -> _Read:
        """A call whose reply `shape` reads; a reply it cannot read is an error with no body."""
        reply = self._call(method, path, token.value, **more)
        try:
            return shape(reply)
        except (KeyError, TypeError, IndexError):
            raise GitHubError(0, method, path, "the reply does not have the shape") from None

    def token(self, repository: str, permissions: Mapping[str, str]) -> Token:
        app = Token(self._app_token(), "", {})
        if (installation := self._installations.get(repository)) is None:
            path = f"/repos/{repository}/installation"
            installation = self._read(lambda r: int(r["id"]), "GET", path, app)
            self._installations[repository] = installation
        path = f"/app/installations/{installation}/access_tokens"
        body = {"repositories": [repository.split("/", 1)[1]], "permissions": dict(permissions)}

        def shape(reply: Any) -> Token:
            value, expires = reply["token"], reply["expires_at"]
            if not (isinstance(value, str) and value and isinstance(expires, str)):
                raise TypeError
            return Token(value, expires, dict(reply.get("permissions") or {}))

        try:
            return self._read(shape, "POST", path, app, body=body)
        except GitHubError:
            self._installations.pop(repository, None)  # the installation may have changed
            raise

    def find_pull(self, token: Token, repository: str, branch: str) -> Pull | None:
        owner = repository.split("/", 1)[0]
        query = {"head": f"{owner}:{branch}", "state": "all", "per_page": 100}

        def newest(reply: Any) -> tuple[int | None, int]:
            numbers = sorted((each["state"] == "open", int(each["number"])) for each in reply)
            closed = sum(each["state"] == "closed" and not each["merged_at"] for each in reply)
            return (numbers[-1][1] if numbers else None), closed

        number, closed = self._read(newest, "GET", f"/repos/{repository}/pulls", token, query=query)
        if number is None:
            return None
        pull = self._read(_pull, "GET", f"/repos/{repository}/pulls/{number}", token)
        return replace(pull, closed=closed)

    def open_pull(
        self, token: Token, repository: str, *, branch: str, base: str, title: str, body: str = ""
    ) -> Pull:
        sent = {"head": branch, "base": base, "title": title, "body": body}
        return self._read(_pull, "POST", f"/repos/{repository}/pulls", token, body=sent)

    def required_checks(self, token: Token, repository: str, branch: str) -> tuple[str, ...]:
        def shape(reply: Any) -> tuple[str, ...]:
            required = (reply.get("protection") or {}).get("required_status_checks") or {}
            return tuple(str(context) for context in required.get("contexts") or ())

        return self._read(shape, "GET", f"/repos/{repository}/branches/{branch}", token)

    def checks(self, token: Token, repository: str, sha: str) -> tuple[Check, ...]:
        def shape(reply: Any) -> tuple[int, list[Check]]:
            runs = [
                Check(
                    str(run["name"]),
                    str(run["status"]),
                    run["conclusion"],
                    str(run.get("completed_at") or run.get("started_at") or ""),
                )
                for run in reply["check_runs"]
            ]
            return int(reply["total_count"]), runs

        found: list[Check] = []
        page = 1
        while True:
            query = {"per_page": 100, "page": page}
            path = f"/repos/{repository}/commits/{sha}/check-runs"
            total, runs = self._read(shape, "GET", path, token, query=query)
            found += runs
            if not runs or len(found) >= total:
                return tuple(found)
            page += 1

    def update_branch(self, token: Token, repository: str, number: int, head: str) -> None:
        path = f"/repos/{repository}/pulls/{number}/update-branch"
        self._call("PUT", path, token.value, body={"expected_head_sha": head})

    def reopen(self, token: Token, repository: str, number: int) -> None:
        path = f"/repos/{repository}/pulls/{number}"
        self._call("PATCH", path, token.value, {"state": "closed"})
        try:
            self._call("PATCH", path, token.value, {"state": "open"})
        except GitHubError:  # closed, it is opened again once more: it would be stranded closed
            self._call("PATCH", path, token.value, {"state": "open"})

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        def shape(reply: Any) -> str:
            if reply["merged"] is not True:
                raise TypeError
            return str(reply["sha"])

        path = f"/repos/{repository}/pulls/{number}/merge"
        return self._read(shape, "PUT", path, token, body={"sha": head, "merge_method": method})

    def parents(self, token: Token, repository: str, sha: str) -> tuple[str, ...]:
        path = f"/repos/{repository}/git/commits/{sha}"
        return self._read(lambda r: tuple(str(p["sha"]) for p in r["parents"]), "GET", path, token)

    def on_branch(self, token: Token, repository: str, branch: str, sha: str) -> bool:
        path = f"/repos/{repository}/compare/{branch}...{sha}"
        status = self._read(lambda r: r["status"], "GET", path, token, query={"per_page": 1})
        return status in ("identical", "behind")

    def refs(self, token: Token, repository: str, prefix: str) -> tuple[Ref, ...]:
        path = f"/repos/{repository}/git/matching-refs/{prefix}"
        return self._read(
            lambda r: tuple(Ref(e["ref"], e["object"]["sha"]) for e in r), "GET", path, token
        )

    def create_ref(self, token: Token, repository: str, ref: str, sha: str) -> None:
        self._call("POST", f"/repos/{repository}/git/refs", token.value, {"ref": ref, "sha": sha})

    def delete_ref(self, token: Token, repository: str, ref: str) -> None:
        path = f"/repos/{repository}/git/{ref}"  # ref is fully qualified: git/refs/heads/...
        self._call("DELETE", path, token.value)


@dataclass(frozen=True)
class Target:
    """Where an item's change goes: the repository and its base branch.

    `workflow_files`: the lane declares workflow files there, so the merge token asks for the
    workflows permission. `checks` names the checks a head must pass. None: the base branch's
    required checks, and when it requires none, every check run of the head, of which there
    must be at least one. An empty tuple: the repository runs no checks on a pull request.
    """

    repository: str
    base: str
    workflow_files: bool = False
    checks: tuple[str, ...] | None = None


# From (tenant, item) to the item's repository and base branch.
TargetLookup = Callable[[str, str], Target]


def branch_of(item: str) -> str:
    """The branch an item's change is pushed to. Its pull request is found by this name."""
    return f"sortyard/{item}"


@dataclass(frozen=True)
class Observation:
    """What one look at GitHub found for a stay. `outcome` is none while the stay is open;
    `detail["waiting"]` then says what it waits on."""

    outcome: str | None
    detail: Mapping[str, Any]

    def reply(self) -> Payload | None:
        """The owner's reply, and what a poller sends with `send_outcome`: none while open."""
        return (
            None if self.outcome is None else {"outcome": self.outcome, "detail": dict(self.detail)}
        )


def _waiting(why: str, **more: Any) -> Observation:
    return Observation(None, {"waiting": why, **more})


class _Adapter:
    PERMISSIONS: ClassVar[Mapping[str, str]] = {}

    def __init__(self, port: GitHub, target_of: TargetLookup) -> None:
        self._port, self._target_of = port, target_of

    def __call__(self, call: Payload) -> Payload | None:
        return self.observe(call).reply()

    def observe(self, call: Payload) -> Observation:
        """Look at GitHub for the stay `call` describes (tenant, item, action, detail)."""
        target = self._target_of(call["tenant"], call["item"])
        permissions = permissions_for(self.PERMISSIONS, target.workflow_files)
        token, branch = self._port.token(target.repository, permissions), branch_of(call["item"])
        if (pull := self._port.find_pull(token, target.repository, branch)) is None:
            return self._stuck(f"no pull request for branch {branch}")
        pull = self._recovered(call, token, target, pull)
        seen = {"pull": pull.number, "head": pull.head}
        if pull.base != target.base:
            return self._stuck(f"pull request targets {pull.base}, not {target.base}", **seen)
        if not pull.open and not pull.merged:
            return self._stuck("pull request is closed unmerged", closed=pull.closed, **seen)
        return self._look(call, target, token, pull, seen)

    def _recovered(self, call: Payload, token: Token, target: Target, pull: Pull) -> Pull:
        return pull

    def _stuck(self, why: str, **seen: Any) -> Observation:
        """A wait nothing on GitHub's side will end."""
        return _waiting(why, **seen)

    def _updated(self, token: Token, repository: str, pull: Pull) -> bool:
        """Whether GitHub took a branch update from the base (422: nothing to do, a conflict)."""
        try:
            self._port.update_branch(token, repository, pull.number, pull.head)
        except GitHubError as error:
            if error.status != 422:
                raise
            return False
        return True

    def _look(
        self, call: Payload, target: Target, token: Token, pull: Pull, seen: dict[str, Any]
    ) -> Observation:
        raise NotImplementedError

    def _checks(self, token: Token, target: Target, pull: Pull) -> tuple[str, list[str]]:
        """`green`, `red` or `pending` for the pull request's head, with the checks that say so
        (the failed ones for `red`). The latest run of each name is the one that counts."""
        if (names := target.checks) is None:
            names = self._port.required_checks(token, target.repository, pull.base) or None
        latest: dict[str, Check] = {}
        runs = self._port.checks(token, target.repository, pull.head)
        for run in sorted(runs, key=lambda run: run.at):
            latest[run.name] = run
        wanted = sorted(latest if names is None else set(names))
        if failed := [name for name in wanted if name in latest and latest[name].failed]:
            return "red", failed
        # A wanted check with no run has not reported: it is pending, not passed.
        if any(name not in latest or not latest[name].done for name in wanted):
            return "pending", wanted
        return ("pending" if names is None and not wanted else "green"), wanted


class CiAdapter(_Adapter):
    """The `ci-adapter` owner of `checking`. It writes only to update a red head's branch."""

    PERMISSIONS = WRITES

    def __init__(
        self, port: GitHub, target_of: TargetLookup, outage: Callable[[], Any] = lambda: None
    ) -> None:
        super().__init__(port, target_of)
        self._outage = outage  # the provider's: true in an outage, false up, none not known
        self._asked: dict[tuple[int, str], Any] = {}  # head -> its runs when asked for again
        self._closing: set[int] = set()  # pull requests closed to be opened again, not yet open

    def observe(self, call: Payload) -> Observation:
        try:
            return super().observe(call)
        except GitHubError:  # GitHub down too: the outage is read first, it is the finding
            if call.get("action") != RERUN_ACTION or self._outage() is not True:
                raise
            return Observation("dependency-unavailable", dict(DEPENDENCY_WAIT))

    def _recovered(self, call: Payload, token: Token, target: Target, pull: Pull) -> Pull:
        """A pull request this adapter closed and could not open: opened again, not stranded."""
        if pull.number not in self._closing or pull.open or pull.merged:
            return pull
        self._port.reopen(token, target.repository, pull.number)
        self._closing.discard(pull.number)
        return replace(pull, open=True, closed=max(pull.closed - 1, 0))

    def _look(
        self, call: Payload, target: Target, token: Token, pull: Pull, seen: dict[str, Any]
    ) -> Observation:
        if pull.merged:
            return _waiting("pull request is already merged", **seen)
        if call.get("action") == RETRIGGER_ACTION:  # up (unknown is not): asked for again
            if self._outage() is not False:
                return _waiting("nothing says the provider is up", **seen)
            return self._retrigger(token, target, pull, seen)
        # Checking reached its limit (it is the retry): an outage, read before any check run, or
        # a head no check ran on is a dependency to wait on, not a finding to escalate.
        if call.get("action") == RERUN_ACTION and (
            self._outage() is True or not self._port.checks(token, target.repository, pull.head)
        ):
            return Observation("dependency-unavailable", {**seen, **DEPENDENCY_WAIT})
        state, names = self._checks(token, target, pull)
        if state == "red" and self._updated(token, target.repository, pull):
            return _waiting("red: branch updated from its base", failed=names, **seen)
        if state == "red":
            return Observation(
                "red", {**seen, "finding": CHECKS_FAILED + ", ".join(names), "failed": names}
            )
        if state == "pending":
            return _waiting("checks pending" if names else "no check has reported", **seen)
        return Observation("green", {**seen, "checks": names})

    def _retrigger(
        self, token: Token, target: Target, pull: Pull, seen: dict[str, Any]
    ) -> Observation:
        """The provider is up: a head whose runs are all there is checked as it stands. A head
        with a red run, or a wanted check that has no run, is asked for once (updated from its
        base, else closed and opened again) and then checked as it stands: what it shows after
        that is fresh, and a fresh red is checking's to read. A head with no run is asked for
        and checking resumes at once; a red run waits only until the asking is done."""
        runs = self._port.checks(token, target.repository, pull.head)
        state, key = self._checks(token, target, pull)[0], (pull.number, pull.head)
        seen_runs = tuple(sorted((r.name, r.status, r.conclusion, r.at) for r in runs))
        if runs and state == "green":
            return Observation("operational", seen)
        if key in self._asked:  # asked: what it shows once its runs changed is fresh
            fresh = runs and self._asked[key] != seen_runs
            return Observation("operational", seen) if fresh else _waiting("checks asked", **seen)
        self._closing.add(pull.number)
        if not self._updated(token, target.repository, pull):
            self._port.reopen(token, target.repository, pull.number)
        self._closing.discard(pull.number)
        self._asked[key] = seen_runs
        return Observation(None if runs else "operational", seen)


class MergeAdapter(_Adapter):
    """The `merge-adapter` owner of `merging`.

    Nothing waits here on something that cannot clear by itself: a head with new commits
    answers `moved` (back to checking and review), and what only a change to the pull request
    can clear answers `conflict` with a finding that is the same on every look, so the
    repeat-finding limit of `fixing` bounds it.
    """

    PERMISSIONS = WRITES

    def __init__(self, port: GitHub, target_of: TargetLookup, *, method: str = "squash") -> None:
        super().__init__(port, target_of)
        self._method = method

    def _stuck(self, why: str, **seen: Any) -> Observation:
        return Observation("conflict", {**seen, "finding": why})

    def _reviewed(self, token: Token, repository: str, pull: Pull, reviewed: Any) -> bool:
        """Whether the head is the reviewed commit, or the reviewed commit with only merges of
        the base branch on top: a moved base does not ask for another review (3.6)."""
        sha = pull.head
        for _ in range(BASE_MERGES):
            if sha == reviewed or not isinstance(reviewed, str):
                break
            parents = self._port.parents(token, repository, sha)
            if len(parents) != 2 or not self._port.on_branch(
                token, repository, pull.base, parents[1]
            ):
                return False
            sha = parents[0]
        return bool(sha == reviewed)

    def _look(
        self, call: Payload, target: Target, token: Token, pull: Pull, seen: dict[str, Any]
    ) -> Observation:
        repository, reviewed = target.repository, (call.get("detail") or {}).get("head")
        seen = {**seen, "reviewed": reviewed}
        if pull.merged:
            return Observation("merged", {**seen, "sha": pull.merge_sha})
        if not self._reviewed(token, repository, pull, reviewed):
            return Observation("moved", seen)
        if pull.mergeable is False:
            return self._stuck(f"merge conflict with {pull.base}", **seen)
        if pull.mergeable is None or pull.mergeable_state == "unknown":
            return _waiting("GitHub has not said yet whether it merges", **seen)
        behind = pull.mergeable_state == "behind"
        if behind or call.get("action") == UPDATE_BRANCH_ACTION:
            if self._updated(token, repository, pull):
                return _waiting("branch updated from its base", **seen)
            if behind:
                return _waiting("branch update under way", **seen)
        state, names = self._checks(token, target, pull)
        if state == "red":
            return self._stuck(CHECKS_FAILED + ", ".join(names), **seen)
        if state == "pending":
            return _waiting("checks pending on the head to merge", **seen)
        if pull.mergeable_state not in MERGEABLE_STATES:
            return self._stuck(f"GitHub will not merge: {pull.mergeable_state}", **seen)
        try:
            merged = self._port.merge(token, repository, pull.number, pull.head, self._method)
        except GitHubError as error:
            if error.status not in (405, 409, 422):
                raise
            # GitHub would not. Look again before saying why: it may be merged by now (this
            # call delivered twice), or the head moved under the call.
            now = self._port.find_pull(token, repository, branch_of(call["item"]))
            if now is not None and now.merged:
                return Observation("merged", {**seen, "sha": now.merge_sha})
            if error.status == 409 or now is None or now.head != pull.head:
                return _waiting("the head moved under the merge", **seen)
            if now.mergeable_state == "behind":
                # Another pull request merged into a strict base after this one was found
                # mergeable: the next observation updates the branch.
                return _waiting("base moved; the branch is updated next", **seen)
            if now.mergeable is None or now.mergeable_state == "unknown":
                # GitHub is recomputing (another pull request merged into the base): it has
                # not answered yet, so say nothing; the next observation reads it again.
                return _waiting("GitHub is recomputing after the refusal", **seen)
            return self._stuck(f"merge refused: {error.said}", **seen)
        return Observation("merged", {**seen, "sha": merged})


class RepositoryProbe:
    """The preflight probe of a `repository` need (`sortyard.kernel.preflight.Probe`)."""

    def __init__(
        self,
        port: GitHub,
        *,
        scratch_prefix: str = SCRATCH_PREFIX,
        unique: Callable[[], str] = lambda: secrets.token_hex(8),
    ) -> None:
        self._port, self._prefix, self._unique = port, scratch_prefix, unique

    def __call__(self, need: Need, lane: Lane) -> ProbeResult:
        if (
            declared := lane.repositories.get(need.name) if need.kind == REPOSITORY else None
        ) is None:
            return ProbeResult(False, f"lane {lane.name} declares no repository for {need.text}")
        wanted = permissions_for({"contents": "write"}, declared.workflow_files)
        ref = self._prefix + self._unique()
        try:
            token = self._port.token(need.name, wanted)
            if short := sorted(k for k, v in wanted.items() if token.permissions.get(k) != v):
                return ProbeResult(False, f"the token for {need.name} lacks {', '.join(short)}")
            if not (heads := self._port.refs(token, need.name, "heads")):
                return ProbeResult(False, f"{need.name} has no branch to point a scratch ref at")
            self._port.create_ref(token, need.name, ref, heads[0].sha)
        except GitHubError as error:
            return ProbeResult(False, str(error))
        try:
            self._port.delete_ref(token, need.name, ref)
        except GitHubError as error:
            return ProbeResult(False, f"pushed {ref} but could not delete it: {error}")
        return ProbeResult(True, f"pushed and deleted {ref} in {need.name}")
