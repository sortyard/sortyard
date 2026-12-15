"""The GitHub port, and the three things a lane runs on it (HARNESS-V3 sections 3.1, 3.3).

`GitHub` is the port: mint an installation token scoped to one repository with named permissions and
revoke one, find and open the pull request of a branch, read the required checks of a base branch
and the check runs of a head commit, update a pull request branch, merge with the head commit
matched, read a commit's parents and whether a commit is on a branch, and list, create and delete
refs. `HttpGitHub` is the real client (standard library HTTP, the App's JSON web token signed with
`cryptography`: SY-DEC-008).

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
  another base, blocked) answers `conflict` with a finding. A merge GitHub refuses (405, 409,
  422) with the head unchanged waits, and the next observation looks at the pull request from the
  start; the same head refused three times in a row with no branch update between answers
  `conflict` ("merge refused"). That count is kept in the stay's detail (`refusals`), saved
  by the adapter's `count` and read back from the call, so it survives a restart.
- `RepositoryProbe`, the preflight probe of a `repository` need: pushes and deletes a scratch
  ref with a token minted for that one repository, and for a repository declared with
  workflow-files asks for, and checks it was given, the workflows permission.

There is no webhook receiver, so everything is poll-shaped. An owner is called with the item
workflow's call and answers at once when GitHub already knows the result; otherwise it answers
nothing and the stay stays open. `observe` is the same look for a poller: it returns an
`Observation` whose `outcome` is none while the stay is open (`detail["waiting"]` says why) and
whose `reply()` is what to send with `send_outcome`. Both are safe to call twice for one
dispatch: nothing is remembered between calls (what must be, the merge adapter saves on the
stay), and the pull request of an item is found each
time by its branch name, `sortyard/<item id>`.

A token is never printed or returned in an error: `Token` hides its value from `repr`, and a
`GitHubError` carries only the status, the method, the path and GitHub's own message.
"""

from __future__ import annotations

import base64
import email.utils
import http.client
import json
import math
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any, ClassVar, Protocol, TypeVar

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from sortyard.kernel.capabilities import REPOSITORY, Lane, Need
from sortyard.kernel.item import (
    BASE_LOG,
    HEAD,
    LIMIT_STATUS,
    OUTPUT_UNAVAILABLE,
    RED_ON_BASE,
    RUNNING,
    UNREVIEWED,
    Payload,
    logged,
)
from sortyard.kernel.item import MERGE_OWNER as MERGE_OWNER  # the owner this module is
from sortyard.kernel.preflight import ProbeResult
from sortyard.lane.retry import STANDARD, Policy, Retryable, retry

# The committer of a commit GitHub makes itself (a branch update's merge), which it signs.
GITHUB_COMMITTER = "noreply@github.com"
API = "https://api.github.com"
API_VERSION = "2022-11-28"
CI_OWNER = "ci-adapter"
UPDATE_BRANCH_ACTION = "update-branch"
# The merging stay's detail key that counts GitHub's refusals of one head ({"head", "count"}),
# and how many in a row, with no branch update between, are a finding.
REFUSALS = "refusals"
REFUSED_LIMIT = 3
# Check conclusions that count as passed; any other conclusion of a completed check failed.
PASSED = frozenset({"success", "neutral", "skipped"})
# The conclusion of a run stopped before it gave a result (a newer push, a person, a runner
# lost): not a result of the change, so the CI adapter re-runs it rather than read it as red
# (owner intent I128 and its addendum; lifts SY-DEC-040's `rerun = 0` for cancelled runs only).
CANCELLED = "cancelled"
# The checking stay's detail key showing the cancelled runs re-run on a head ({"head", "count",
# "said"}, `said` the JSON of {run id: [check, status]}): what the re-run ledger (`Reruns`) holds
# for the head as the look read it. The ledger, not this detail, decides: a run id is re-run at
# most once, and a head (all its checks together) at most `RERUNS_PER_HEAD` times.
RERUNS = "reruns"
RERUNS_PER_HEAD = 2
RERUN_ASKED = "cancelled: re-run requested"
# What a re-run asks of a token, and GitHub's answers that refuse it (never retried).
RERUN_WRITES: Mapping[str, str] = {"actions": "write"}
RERUN_REFUSED = frozenset({403, 404, 422})
# A claim on the re-run ledger: `CLAIMED` (this look asks), `TAKEN` (the run was claimed before,
# by this look's stay or another), `FULL` (the head has `RERUNS_PER_HEAD` claims), `UNKEPT` (no
# ledger to keep it in: nothing is asked). A claim's status: `CLAIMED` (asked, no answer read),
# `ASKED` (GitHub took it) or `REFUSED`.
CLAIMED, TAKEN, FULL, UNKEPT = "claimed", "taken", "full", "unkept"
ASKED, REFUSED = "asked", "refused"
# The `mergeable_state` values GitHub gives a pull request it would merge now.
MERGEABLE_STATES = frozenset({"clean", "unstable", "has_hooks"})
SCRATCH_PREFIX = "refs/heads/sortyard-probe/"
CHECKS_FAILED = "checks failed: "
NO_RUN = "no check run started for head "
# A head GitHub runs no check for because its pull request conflicts with the base branch
# (GitHub starts no pull_request workflow then): red at once, for a fix that merges the base.
CONFLICTED = "the pull request conflicts with its base branch at head "
# A red head whose failed checks' output could not be read (sy-red-carries-failure, plan C1): the
# outcome (`OUTPUT_UNAVAILABLE`) is offered only to a stay whose table takes it (its `outcomes`).
# The key of the stay's detail counting the looks that found it unread, per head, and how many
# such looks end the stay.
UNREAD = "output_unread"
UNREAD_LOOKS = 2
# A head whose checks are green but whose pull request GitHub calls `blocked` (e.g. read just
# after the last required check completed: GitHub recomputes the merge
# state after a check run, not with it). The key of the merging stay's detail counting the
# looks that found it so, per head; only that many looks on one head (about a minute at the
# observer's default 15 s) are a finding, the same on every look after.
# `blocked` alone is read again: the other states that are not mergeable (`draft`, `dirty`)
# do not clear by themselves.
BLOCKED = "blocked"
UNMERGEABLE = "unmergeable"
UNMERGEABLE_LOOKS = 4
# The detail key saying whether the check names in it (`failed`, `checks`, a finding or wait that
# lists them) are configured ones (`Target.checks`, the base's required checks): True. Otherwise
# they are whatever names the head's check runs gave GitHub, text the branch's code chose, and
# the API's history of an item's stays withholds them (listItemRuns).
CHECKS_CONFIGURED = "checks_configured"
DEPENDENCY = "dependency:github-actions"  # the need checking waits on while Actions is down
# The need an item waits on while the checks its head failed are red on its base's head too
# (sy-red-on-base, plan C3): the wait polls the base head and ends (operational) once those
# checks have passed there. Its detail names the repository, the base and the checks.
BASE_GREEN = "base-green"
# What the adapters that update or merge a pull request ask for.
WRITES: Mapping[str, str] = {"contents": "write", "pull_requests": "write", "checks": "read"}
# What GitHub answers a revocation of a token that is expired or revoked already: done.
REVOKED = frozenset({401, 404})
# How many merges of the base on top of the reviewed commit are followed before giving up.
BASE_MERGES = 10
# A symbolic link's mode in a git tree: its target is not merged line by line.
SYMLINK = "120000"
_Read = TypeVar("_Read")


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
    head_ref: str | None = None
    head_repository: str | None = None
    base_repository: str | None = None


@dataclass(frozen=True)
class Check:
    """One check run of a commit."""

    name: str
    status: str
    conclusion: str | None
    at: str = ""  # when it completed, else when it started: the latest run of a name counts
    id: int = 0  # the run's id (0: not known)
    started: str = ""  # when it started (empty: not known)

    @property
    def seconds(self) -> float | None:
        """How long a completed run took, from its start to its end; None when not known."""
        if not self.done or not self.started or not self.at:
            return None
        try:
            began, ended = (
                datetime.fromisoformat(t.replace("Z", "+00:00")) for t in (self.started, self.at)
            )
        except ValueError:
            return None
        taken = (ended - began).total_seconds()
        return taken if taken >= 0 else None

    @property
    def done(self) -> bool:
        return self.status == "completed"

    @property
    def failed(self) -> bool:
        return self.done and self.conclusion not in PASSED

    @property
    def cancelled(self) -> bool:
        return self.done and self.conclusion == CANCELLED


@dataclass(frozen=True)
class Ref:
    name: str  # fully qualified: refs/heads/main
    sha: str


@dataclass(frozen=True)
class Entry:
    """One entry of a git tree, whole: its mode (the executable bit, a link), its kind
    (`blob`, `tree` or `commit`, a submodule) and its object."""

    mode: str
    kind: str
    sha: str


class GitHub(Protocol):
    """What a lane asks of GitHub. `repository` is always `owner/name`."""

    def token(self, repository: str, permissions: Mapping[str, str]) -> Token:
        """A new installation token for that one repository with those permissions only."""

    def revoke(self, token: str) -> None:
        """Revoke the installation token `token` (its value) at GitHub: every call made with it,
        a push too, is refused from then on. One GitHub answers 401 or 404 for (expired, or
        revoked already) counts as revoked; any other failure raises `GitHubError`."""

    def find_pull(self, token: Token, repository: str, branch: str) -> Pull | None:
        """The pull request of a branch of the repository: the open one, else the newest."""

    def open_pull(
        self, token: Token, repository: str, *, branch: str, base: str, title: str, body: str = ""
    ) -> Pull: ...

    def required_checks(self, token: Token, repository: str, branch: str) -> tuple[str, ...]:
        """The checks the branch's protection requires; none for an unprotected branch."""

    def checks(self, token: Token, repository: str, sha: str) -> tuple[Check, ...]: ...

    def rerun_job(self, token: Token, repository: str, run_id: int) -> None:
        """Re-run the GitHub Actions job a check run is (its id is the job's id), on a token
        with actions: write."""

    def update_branch(self, token: Token, repository: str, number: int, head: str) -> None:
        """Bring the pull request's branch up to date with its base, if its head is `head`."""

    def pull(self, token: Token, repository: str, number: int) -> Pull:
        """The pull request of that number."""

    def comment(self, token: Token, repository: str, number: int, body: str) -> None:
        """Add a comment to the pull request (an issue comment)."""

    def close_pull(self, token: Token, repository: str, number: int) -> None:
        """Close the pull request without merging it; its branch is kept."""

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        """Merge the pull request if its head is `head`; the merge commit."""

    def parents(self, token: Token, repository: str, sha: str) -> tuple[str, ...]:
        """The parent commits of a commit, in order."""

    def made_by_github(self, token: Token, repository: str, sha: str) -> bool:
        """Whether GitHub itself made and signed the commit, as it does the merge of a branch
        update (`update_branch`): committed by GitHub and verified. A merge a worker pushed is
        not, whatever it says (trust T2)."""

    def on_branch(self, token: Token, repository: str, branch: str, sha: str) -> bool:
        """Whether the commit is the branch's head or an ancestor of it."""

    def merge_base(self, token: Token, repository: str, base: str, head: str) -> str | None:
        """The commit `base` and `head` last had in common; None when they share none."""

    def tree_of(self, token: Token, repository: str, sha: str) -> str:
        """The root tree of the commit."""

    def tree(self, token: Token, repository: str, sha: str) -> dict[str, Entry] | None:
        """One level of the tree: each name with its whole entry. None when GitHub cuts the
        listing short."""

    def blob(self, token: Token, repository: str, sha: str) -> bytes:
        """The blob's content."""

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
        head_ref=raw["head"].get("ref"),
        head_repository=(raw["head"].get("repo") or {}).get("full_name"),
        base_repository=(raw["base"].get("repo") or {}).get("full_name"),
    )


# The installation-token mint: a write, and the one retried (it changes nothing a second
# mint would not).
MINT = re.compile(r"/app/installations/[0-9]+/access_tokens")


# A credential GitHub's text may carry, wherever it starts (after a letter or `_` too, so no
# word boundary): a token of GitHub's kinds (its documented prefixes), whole, its dotted parts
# included (an installation token is `ghs_...`; a stateless one is `ghs_`, the App's id, `_` and
# a dotted web token), a legacy `v1.` installation token, or a JSON Web Token (an App's). A
# backstop: the values the caller knows are taken out first, exactly.
_PART = r"[A-Za-z0-9_-]+"
CREDENTIAL = re.compile(
    rf"(?:gh[pousr]_{_PART}(?:\.{_PART})*"
    rf"|github_pat_{_PART}(?:\.{_PART})*"
    rf"|v1\.[0-9a-f]{{40}}"
    rf"|eyJ{_PART}(?:\.{_PART})+)"
)

# How many minted tokens an `HttpGitHub` remembers, to take out of what GitHub says: more than
# live at once (each lives an hour).
KNOWN_TOKENS = 512

# A reply's text is cut to this many characters before it is redacted (an error shows its first
# 300): the pattern's work stays small whatever a reply says, and a token the cut splits lies
# past what is shown.
REDACTED_TEXT = 2000

# A known token's dotted part this long or longer is taken out on its own too: a reply may echo
# one part of a stateless token (its signature) and not the rest.
SECRET_PART = 8

# In a reply's text, a run this long of a token's characters with a letter and a digit, not
# hexadecimal alone (a commit's SHA), is taken for a secret: a part of a token no pattern knows
# (another client's signature). GitHub's words are shorter, or have no digit.
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{32,}")
_HEX = re.compile(r"[0-9a-f]+")
_LETTER, _DIGIT = re.compile(r"[A-Za-z]"), re.compile(r"[0-9]")


def _redacted(said: str, known: Iterable[str], *, reply: bool = False) -> str:
    """`said` with every credential taken out: each place it holds a `known` value (the
    request's bearer, the tokens minted) or a dotted part of one, anything shaped like a
    credential (its prefix and every dotted part), and, in a `reply`'s text, any long run that
    looks like a secret. Every place is found in the text as given and the places are merged
    before any is masked, so masking one never hides another from its match (a part shared
    by two tokens, a prefix inside a signature). A reply's text may echo a token other than
    the one the request carried (a mint's reply, a token minted before or through another
    client), whole, in part, or inside other text."""
    values = {value for value in known if value}
    values |= {part for value in values for part in value.split(".") if len(part) >= SECRET_PART}
    spans: list[tuple[int, int]] = []
    for value in values:
        at = said.find(value)
        while at != -1:
            spans.append((at, at + len(value)))
            at = said.find(value, at + 1)
    spans += [match.span() for match in CREDENTIAL.finditer(said)]
    if reply:
        spans += [
            match.span()
            for match in _OPAQUE.finditer(said)
            if _LETTER.search(match[0]) and _DIGIT.search(match[0]) and not _HEX.fullmatch(match[0])
        ]
    merged: list[list[int]] = []
    for start, stop in sorted(spans):
        if merged and start <= merged[-1][1]:  # overlapping or touching: one place
            merged[-1][1] = max(merged[-1][1], stop)
        else:
            merged.append([start, stop])
    shown, end = [], 0
    for start, stop in merged:
        shown += [said[end:start], "[credential]"]
        end = stop
    shown.append(said[end:])
    return "".join(shown)


def _plain(once: Callable[[], _Read]) -> _Read:
    """A call sent once: its error that may pass is raised as it is."""
    try:
        return once()
    except Retryable as failed:
        raise failed.error from None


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
        sleep: Callable[[float], None] = time.sleep,
        retries: Policy = STANDARD,
    ) -> None:
        key = serialization.load_pem_private_key(private_key, password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("a GitHub App key is an RSA private key")
        if not base_url.startswith(("https://", "http://")):
            raise ValueError("base_url must be an http(s) URL")
        self._app_id, self._key, self._clock = app_id, key, clock
        self._base, self._timeout = base_url.rstrip("/"), timeout
        self._sleep, self._retries = sleep, retries
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._installations: dict[str, int] = {}
        # The tokens this port minted, the newest `KNOWN_TOKENS`: never in an error or a log.
        self._minted: deque[str] = deque(maxlen=KNOWN_TOKENS)

    def _app_token(self) -> str:
        """The App's JSON web token (RS256), valid nine minutes; GitHub allows ten."""
        now = int(self._clock())
        claims = {"iat": now - 60, "exp": now + 480, "iss": self._app_id}
        signed = ".".join(
            _b64(json.dumps(part, separators=(",", ":")).encode())
            for part in ({"alg": "RS256", "typ": "JWT"}, claims)
        )
        signature = self._key.sign(signed.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signed}.{_b64(signature)}"

    def _call(
        self,
        method: str,
        path: str,
        bearer: str,
        body: Mapping[str, Any] | None = None,
        query: Mapping[str, Any] | None = None,
    ) -> Any:
        """One call to GitHub. A read (GET) or an installation-token mint that got no answer,
        or an answer of 429 or 5xx (or a 403 that says the rate limit is spent or asks for a
        wait), is tried again within `retries` (Retry-After and x-ratelimit-reset honoured);
        every other write is sent once. When no try is left, the last try's `GitHubError`, as
        a single try raises it."""
        once = lambda: self._once(method, path, bearer, body, query)  # noqa: E731
        if not (method == "GET" or (method == "POST" and MINT.fullmatch(path))):
            return _plain(once)
        return retry(
            once, policy=self._retries, sleep=self._sleep, clock=self._clock, jitter=self._jitter
        )

    def _jitter(self) -> float:
        return secrets.randbelow(1 << 16) / (1 << 16)

    def _wait(self, status: int, headers: Any) -> float | None:
        """The wait GitHub asked for in its reply's headers, if it asked for one: the longest
        of Retry-After and, on a 403 or 429 with the rate limit spent, x-ratelimit-reset. A
        header that is no finite number or date is not a wait."""
        if headers is None:
            return None
        asked: list[float] = []
        if status in (403, 429) and headers.get("x-ratelimit-remaining") == "0":
            with suppress(TypeError, ValueError):
                asked.append(float(headers["x-ratelimit-reset"]) - self._clock())
        after = headers.get("retry-after")
        if after is not None:
            try:
                asked.append(float(after))
            except ValueError:
                with suppress(TypeError, ValueError, OverflowError):
                    at = email.utils.parsedate_to_datetime(after).timestamp()
                    asked.append(at - self._clock())
        finite = [wait for wait in asked if math.isfinite(wait)]
        return max(finite) if finite else None

    def _once(
        self,
        method: str,
        path: str,
        bearer: str,
        body: Mapping[str, Any] | None,
        query: Mapping[str, Any] | None,
    ) -> Any:
        """One try; an error that may pass is raised as `Retryable` around its `GitHubError`."""
        path = urllib.parse.quote(path, safe="/")
        url = self._base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        # What an error and the retry log name: the path, with any credential in it taken out.
        known = (bearer, *self._minted.copy())
        path = _redacted(path, known)
        what = f"{method} {path}"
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
            except (ValueError, KeyError, TypeError, OSError, http.client.HTTPException):
                said = error.reason
            shown = _redacted(str(said)[:REDACTED_TEXT], known, reply=True)
            refused = GitHubError(error.code, method, path, shown[:300])
            wait = self._wait(error.code, error.headers)
            # A 403 is a rate limit (to wait out) when it says the limit is spent, or when it
            # asks for a wait (GitHub's secondary limits); a plain 403 is a refusal.
            limited = (
                error.code == 403
                and error.headers is not None
                and (
                    error.headers.get("x-ratelimit-remaining") == "0"
                    or error.headers.get("retry-after") is not None
                )
            )
            if error.code == 429 or error.code >= 500 or limited:
                raise Retryable(refused, wait, what) from None
            raise refused from None
        except (OSError, http.client.HTTPException) as error:  # no answer, or a broken one
            lost = GitHubError(0, method, path, f"no answer ({type(error).__name__})")
            raise Retryable(lost, None, what) from None
        # Raised outside the handler: the decode error, which holds the reply (a minted token),
        # is then no exception's context either.
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            pass
        raise GitHubError(0, method, path, "the reply is not JSON")

    def _read(
        self, shape: Callable[[Any], _Read], method: str, path: str, token: Token, **more: Any
    ) -> _Read:
        """A call whose reply `shape` reads; a reply it cannot read is an error with no body."""
        reply = self._call(method, path, token.value, **more)
        try:
            return shape(reply)
        except (KeyError, TypeError, IndexError):
            shown = _redacted(path, (token.value, *self._minted.copy()))
            raise GitHubError(0, method, shown, "the reply does not have the shape") from None

    def token(self, repository: str, permissions: Mapping[str, str]) -> Token:
        app = Token(self._app_token(), "", {})
        installation = self._installations.get(repository)
        if installation is None:
            path = f"/repos/{repository}/installation"
            installation = self._read(lambda r: int(r["id"]), "GET", path, app)
            self._installations[repository] = installation
        path = f"/app/installations/{installation}/access_tokens"
        body = {"repositories": [repository.split("/", 1)[1]], "permissions": dict(permissions)}

        def shape(reply: Any) -> Token:
            value, expires = reply["token"], reply["expires_at"]
            if not (isinstance(value, str) and value and isinstance(expires, str)):
                raise TypeError
            self._minted.append(value)
            return Token(value, expires, dict(reply.get("permissions") or {}))

        try:
            return self._read(shape, "POST", path, app, body=body)
        except GitHubError:
            self._installations.pop(repository, None)  # the installation may have changed
            raise

    def revoke(self, token: str) -> None:
        # DELETE /installation/token, authenticated with the token itself (204 No Content).
        try:
            self._call("DELETE", "/installation/token", token)
        except GitHubError as error:
            if error.status not in REVOKED:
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
                    int(run.get("id") or 0),
                    str(run.get("started_at") or ""),
                )
                for run in reply["check_runs"]
            ]
            return int(reply["total_count"]), runs

        found: list[Check] = []
        path = f"/repos/{repository}/commits/{sha}/check-runs"
        query = {"per_page": 100, "page": 1}
        while True:
            total, runs = self._read(shape, "GET", path, token, query=query)
            found += runs
            if not runs or len(found) >= total:
                return tuple(found)
            query["page"] += 1

    def rerun_job(self, token: Token, repository: str, run_id: int) -> None:
        # A write: sent once (`_call`), so the same job is never asked to re-run twice here.
        self._call("POST", f"/repos/{repository}/actions/jobs/{int(run_id)}/rerun", token.value)

    def update_branch(self, token: Token, repository: str, number: int, head: str) -> None:
        path = f"/repos/{repository}/pulls/{number}/update-branch"
        self._call("PUT", path, token.value, body={"expected_head_sha": head})

    def pull(self, token: Token, repository: str, number: int) -> Pull:
        return self._read(_pull, "GET", f"/repos/{repository}/pulls/{number}", token)

    def comment(self, token: Token, repository: str, number: int, body: str) -> None:
        self._call(
            "POST", f"/repos/{repository}/issues/{number}/comments", token.value, {"body": body}
        )

    def close_pull(self, token: Token, repository: str, number: int) -> None:
        path = f"/repos/{repository}/pulls/{number}"
        self._call("PATCH", path, token.value, body={"state": "closed"})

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

    def made_by_github(self, token: Token, repository: str, sha: str) -> bool:
        path = f"/repos/{repository}/git/commits/{sha}"

        def shape(reply: Any) -> bool:
            committer = reply.get("committer") or {}
            verified = (reply.get("verification") or {}).get("verified") is True
            return verified and committer.get("email") == GITHUB_COMMITTER

        return bool(self._read(shape, "GET", path, token))

    def on_branch(self, token: Token, repository: str, branch: str, sha: str) -> bool:
        path = f"/repos/{repository}/compare/{branch}...{sha}"
        status = self._read(lambda r: r["status"], "GET", path, token, query={"per_page": 1})
        return status in ("identical", "behind")

    def merge_base(self, token: Token, repository: str, base: str, head: str) -> str | None:
        path = f"/repos/{repository}/compare/{base}...{head}"

        def shape(reply: Any) -> str | None:
            found = (reply.get("merge_base_commit") or {}).get("sha")
            return str(found) if found else None

        return self._read(shape, "GET", path, token, query={"per_page": 1})

    def tree_of(self, token: Token, repository: str, sha: str) -> str:
        path = f"/repos/{repository}/git/commits/{sha}"
        return self._read(lambda r: str(r["tree"]["sha"]), "GET", path, token)

    def tree(self, token: Token, repository: str, sha: str) -> dict[str, Entry] | None:
        def shape(reply: Any) -> dict[str, Entry] | None:
            if reply["truncated"] is not False:
                return None
            return {
                str(each["path"]): Entry(str(each["mode"]), str(each["type"]), str(each["sha"]))
                for each in reply["tree"]
            }

        return self._read(shape, "GET", f"/repos/{repository}/git/trees/{sha}", token)

    def blob(self, token: Token, repository: str, sha: str) -> bytes:
        def shape(reply: Any) -> bytes:
            content, encoding = reply["content"], reply["encoding"]
            if encoding == "base64":
                return base64.b64decode(content)
            if encoding == "utf-8":
                return str(content).encode()
            raise TypeError

        return self._read(shape, "GET", f"/repos/{repository}/git/blobs/{sha}", token)

    def refs(self, token: Token, repository: str, prefix: str) -> tuple[Ref, ...]:
        def shape(reply: Any) -> tuple[Ref, ...]:
            return tuple(Ref(str(each["ref"]), str(each["object"]["sha"])) for each in reply)

        return self._read(shape, "GET", f"/repos/{repository}/git/matching-refs/{prefix}", token)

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
    resolver: str | None = None  # the lane's: who a fault of the pipeline is put to


# From (tenant, item) to the item's repository and base branch.
TargetLookup = Callable[[str, str], Target]
# The CI provider's status: true when down, false when operational, none when it was not read.
Outage = Callable[[], bool | None]
# Count in the detail of the open stay a call describes (tenant, item, dispatch), under a key:
# `count(call, key, head, said)` adds one refusal of `head` (another head starts again at one),
# or resets the count to zero when `said` is None, in one step of the store, so observations of
# one stay at once each count; it answers the count saved, which the next observation reads back
# in the call's detail, or None when nothing was saved (no store, or the stay was left).
Count = Callable[[Payload, str, str, str | None], int | None]


class Reruns(Protocol):
    """The re-run ledger: the cancelled runs the CI adapter asked GitHub to re-run, by
    repository and run id, kept apart from any stay (a checking stay's retry is a new stay) and
    any process (a kernel restart), so a run is asked at most once and a head at most `most`
    times, whichever look, stay or process asks."""

    def kept(self, repository: str, head: str) -> dict[int, tuple[str, str]]:
        """The claims on `head`: run id to (check name, status)."""
        ...

    def claim(self, repository: str, head: str, run_id: int, name: str, most: int) -> str:
        """Claim the re-run of `run_id` before it is asked, in one step: `CLAIMED`, or `TAKEN`
        when it was claimed before, `FULL` when `head` has `most` claims, `UNKEPT` when there
        is no ledger. A claim is kept whatever comes of the ask."""
        ...

    def settle(self, repository: str, run_id: int, status: str) -> None:
        """What came of a claimed re-run's ask (`ASKED` or `REFUSED`)."""
        ...


class MemoryReruns:
    """A re-run ledger in memory, for a CI adapter with no store: it holds across looks and
    stays of one process only. One lock, so looks at once claim in turn."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._claims: dict[tuple[str, int], tuple[str, str, str]] = {}

    def kept(self, repository: str, head: str) -> dict[int, tuple[str, str]]:
        with self._lock:
            return {
                run: (name, status)
                for (repo, run), (at, name, status) in self._claims.items()
                if (repo, at) == (repository, head)
            }

    def claim(self, repository: str, head: str, run_id: int, name: str, most: int) -> str:
        with self._lock:
            if (repository, run_id) in self._claims:
                return TAKEN
            on = [at for (repo, _), (at, _, _) in self._claims.items() if repo == repository]
            if on.count(head) >= most:
                return FULL
            self._claims[(repository, run_id)] = (head, name, CLAIMED)
            return CLAIMED

    def settle(self, repository: str, run_id: int, status: str) -> None:
        with self._lock:
            if (repository, run_id) in self._claims:
                head, name, _ = self._claims[(repository, run_id)]
                self._claims[(repository, run_id)] = (head, name, status)


# Keeps the durations of a repository's completed check runs (sortyard.check_run_duration), from
# which an item's checking limit is worked out at admission (sy-checking-limit-from-history).
# By repository, base branch and head, so a limit is worked out from the checks the base wants now.
Durations = Callable[[str, str, str, Sequence[Check]], None]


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
        if self.outcome is None:
            return None
        return {"outcome": self.outcome, "detail": dict(self.detail)}


def _waiting(why: str, **more: Any) -> Observation:
    return Observation(None, {"waiting": why, **more})


class _Adapter:
    PERMISSIONS: ClassVar[Mapping[str, str]] = WRITES

    def __init__(
        self, port: GitHub, target_of: TargetLookup, outage: Outage = lambda: None
    ) -> None:
        self._port, self._target_of, self._outage = port, target_of, outage

    def __call__(self, call: Payload) -> Payload | None:
        return self.observe(call).reply()

    def observe(self, call: Payload) -> Observation:
        """Look at GitHub for the stay `call` describes (tenant, item, action, detail)."""
        call = {**call, "begun": time.monotonic()}
        target = self._target_of(call["tenant"], call["item"])
        permissions = permissions_for(self.PERMISSIONS, target.workflow_files)
        token = self._port.token(target.repository, permissions)
        branch = branch_of(call["item"])
        pull = self._port.find_pull(token, target.repository, branch)
        if pull is None:
            return self._stuck(f"no pull request for branch {branch}")
        seen = {"pull": pull.number, "head": pull.head}
        if pull.base != target.base:
            return self._stuck(f"pull request targets {pull.base}, not {target.base}", **seen)
        if not pull.open and not pull.merged:
            return self._stuck("pull request is closed unmerged", closed=pull.closed, **seen)
        return self._look(call, target, token, pull, seen)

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

    def _red(
        self, call: Payload, token: Token, target: Target, pull: Pull, names: list[str]
    ) -> dict[str, Any]:
        """A red head's finding, failed checks and what they said (a port's `failed_output`)."""
        read = getattr(self._port, "failed_output", lambda *_: "output unavailable: not read")
        said = read(token, target.repository, pull.head, names, call)
        return {"finding": CHECKS_FAILED + ", ".join(names), "failed": names, "output": said}

    def _checks(
        self,
        token: Token,
        target: Target,
        pull: Pull,
        ran: dict[str, Check] | None = None,
        *,
        cancelled: bool = False,
    ) -> tuple[str, list[str], dict[str, bool]]:
        """`green`, `red` or `pending` for the pull request's head, with the checks that say so
        (the failed ones for `red`). The latest run of each name is the one that counts. The
        third is the detail entry saying whether those names are configured (`CHECKS_CONFIGURED`):
        with none configured they are the names GitHub reported for the head's runs. `ran`, when
        given, is filled with the latest run of each wanted name, whatever the head's state.
        With `cancelled`, a head whose failed checks' latest runs were all cancelled is
        `cancelled` (with those checks), not red; one with a check that failed otherwise is red
        on the checks that failed otherwise only."""
        names = target.checks
        if names is None:
            names = self._port.required_checks(token, target.repository, pull.base) or None
        named = {CHECKS_CONFIGURED: names is not None}
        runs = self._port.checks(token, target.repository, pull.head)
        latest = {run.name: run for run in sorted(runs, key=lambda run: run.at)}
        wanted = sorted(latest if names is None else set(names))
        if ran is not None:
            ran.update((name, latest[name]) for name in wanted if name in latest)
        failed = [name for name in wanted if name in latest and latest[name].failed]
        if cancelled and failed:
            genuine = [name for name in failed if not latest[name].cancelled]
            return ("red", genuine, named) if genuine else (CANCELLED, failed, named)
        if failed:
            return "red", failed, named
        # A wanted check with no run has not reported: it is pending, not passed.
        if any(name not in latest or not latest[name].done for name in wanted):
            return "pending", wanted, named
        return ("pending" if names is None and not wanted else "green"), wanted, named


def readable(output: Any) -> bool:
    """Whether a red head's `output` (a port's `failed_output`) carries every failed check's log
    as read, so a fix can see what failed: each entry's job was read (it has its `failure`) and
    says something (failed tests, failed steps or log text). Text alone (not read, no room), no
    entries, an entry that only says why its read failed, or a read that came back empty, and
    so one failed check's output read while another's was not, are not."""
    checks = output.get("checks") if isinstance(output, Mapping) else None
    if not isinstance(checks, list) or not checks:
        return False
    for entry in checks:
        failure = entry.get("failure") if isinstance(entry, Mapping) else None
        if not isinstance(failure, Mapping):
            return False
        log = entry.get("log")
        said = failure.get("failed_tests") or failure.get("failed_steps")
        if not said and not (isinstance(log, str) and log.strip()):
            return False
    return True


def failed_tests(output: Any) -> dict[str, set[str]]:
    """The failed tests each failed check's read `output` names, by check (none when unread)."""
    checks = output.get("checks") if isinstance(output, Mapping) else None
    found: dict[str, set[str]] = {}
    for entry in checks if isinstance(checks, list) else []:
        failure = entry.get("failure") if isinstance(entry, Mapping) else None
        tests = failure.get("failed_tests") if isinstance(failure, Mapping) else None
        if isinstance(tests, list):
            named = {str(t.get("test")) for t in tests if isinstance(t, Mapping) and t.get("test")}
            found[str(entry.get("check"))] = named
    return found


def base_head(port: GitHub, token: Token, target: Target) -> str | None:
    """The commit the base branch is at, or None when GitHub does not list it."""
    ref = f"refs/heads/{target.base}"
    listed = port.refs(token, target.repository, f"heads/{target.base}")
    return next((r.sha for r in listed if r.name == ref), None)


def base_green(port: GitHub, target: Target, detail: Mapping[str, Any]) -> bool | None:
    """The wait on `BASE_GREEN` (sy-red-on-base): True once every check the wait names has
    passed on the base branch's current head, False while one is still red there, None while one
    is pending (or the base cannot be read). No check is re-run (SY-DEC-040: rerun 0)."""
    names = detail.get("base_failed")
    if not isinstance(names, list) or not names:
        return None
    token = port.token(target.repository, {"contents": "read", "checks": "read"})
    base = base_head(port, token, target)
    if base is None:
        return None
    runs = port.checks(token, target.repository, base)
    latest = {run.name: run for run in sorted(runs, key=lambda run: run.at)}
    if any(str(n) in latest and latest[str(n)].failed for n in names):
        return False
    if all(str(n) in latest and latest[str(n)].done for n in names):
        return True
    return None


class CiAdapter(_Adapter):
    """The `ci-adapter` owner of `checking`. It writes only to update a red head's branch.

    A red head whose failed checks' output cannot be read is not red when the stay takes
    `output-unavailable` (its detail's `outcomes`, from a table that has it): the look waits and
    the next look reads it again; unread on `UNREAD_LOOKS` looks of the head (counted in the
    stay's detail by `count`), the outcome is output-unavailable, a fault of the pipeline, not
    the change, so no fix is sent. A stay whose table does not take it is answered red as before.

    At a checking limit (the call's cause is `limit`) it reads the CI provider's status first.
    Down: the observation is dependency-unavailable. Not read: nothing is observed, so the limit
    does what it does without this read. Operational: the head is read as usual, and a head with
    no check run at all is red (output-unavailable on a stay that takes it: there is no output
    for a fix). A red head first seen unread at the limit is read once more there, the limit
    being the stay's last look.

    A head whose failed checks' latest runs were all cancelled is not red: no fix is sent. Each
    cancelled run is re-run once (`rerun_job`, on a token with actions: write), a head (all its
    checks together) at most `RERUNS_PER_HEAD` times, and the look waits (`cancelled: re-run
    requested`). Each re-run is claimed on the re-run ledger (`reruns`) before it is asked, so
    neither looks at once, nor a look after a lost answer, nor a retried stay, nor a restart asks
    again; the stay's detail shows the claims (`RERUNS`). That is the one write that restarts CI;
    a failed run is never re-run, and a head with a check that failed otherwise is red on it.
    """

    def __init__(
        self,
        port: GitHub,
        target_of: TargetLookup,
        outage: Outage = lambda: None,
        *,
        count: Count = lambda call, key, head, said: None,
        durations: Durations = lambda repository, base, head, runs: None,
        reruns: Reruns | None = None,
    ) -> None:
        super().__init__(port, target_of, outage)
        self._count, self._durations = count, durations
        self._reruns: Reruns = MemoryReruns() if reruns is None else reruns

    def observe(self, call: Payload) -> Observation:
        if call.get("cause") != LIMIT_STATUS:
            return super().observe(call)
        down = self._outage()
        if down is None:
            return _waiting("the CI provider's status was not read")
        if down:
            return Observation("dependency-unavailable", {"need": DEPENDENCY})
        return super().observe({**call, "runless": True})

    def _look(
        self, call: Payload, target: Target, token: Token, pull: Pull, seen: dict[str, Any]
    ) -> Observation:
        if pull.merged:
            return _waiting("pull request is already merged", **seen)
        ran: dict[str, Check] = {}
        state, names, named = self._checks(token, target, pull, ran, cancelled=True)
        # Every wanted check's run counts, not only the ones that say red: a slow check that
        # passed beside a quick failure is the one the limit must fit.
        self._keep(target.repository, pull, list(ran.values()))
        stay = call.get("detail") or {}
        offered = stay.get("outcomes") if isinstance(stay, Mapping) else None
        takes = isinstance(offered, list) and OUTPUT_UNAVAILABLE in offered
        red: dict[str, Any] | None = None
        if (
            state != "red"
            and pull.mergeable is False
            and not self._port.checks(token, target.repository, pull.head)
        ):
            # GitHub runs no check for a pull request in conflict with its base: no run will
            # come (and a lane that names no check would read green), so it is red now, not
            # output-unavailable at the limit, and the fix merges the base (seen on the
            # sortyard lane 12-08: main moved under a fix).
            why = (
                f"the pull request conflicts with its base {target.base}: GitHub starts no "
                "check for it until the base is merged into the branch"
            )
            return Observation("red", {**seen, "finding": CONFLICTED + pull.head, "reason": why})
        if state == CANCELLED:
            # Not a result of the change: never red, so no fix is sent on it.
            return self._rerun(call, stay, target, pull, [ran[n] for n in names], seen, named)
        if state == "red" and isinstance(offered, list) and RED_ON_BASE in offered:
            # Compared with the base before the branch is brought up to date (sy-red-on-base,
            # C3): red on the base too, no update starts a new check while the base is red;
            # the item waits on the base going green and is brought up to date after.
            red = self._red(call, token, target, pull, names)
            on_base = self._on_base(call, token, target, names, red["output"])
            if on_base is not None:  # no fix: the item waits on the base going green
                return Observation(RED_ON_BASE, {**seen, **named, **red, **on_base})
        if state == "red" and not call.get("runless"):
            if self._updated(token, target.repository, pull):
                return _waiting("red: branch updated from its base", failed=names, **named, **seen)
            # GitHub refused the update (422): nothing to update, a conflict, or a head that
            # moved. The pull request read before is not evidence of which (its mergeable may be
            # stale, or not computed yet), so it is read again now.
            again = self._port.find_pull(token, target.repository, branch_of(call["item"]))
            if again is None or again.head != pull.head or again.base != pull.base:
                return _waiting("red: the pull request moved while it was read", **seen)
            if again.mergeable is None:
                return _waiting("red: GitHub has not computed whether it merges yet", **seen)
            if again.mergeable is False:
                # A conflict with the base: no update and no check will run on a newer head
                # until the base is merged in. The red read is of a head that stays behind, so
                # the fix is the base merged in (a new head, checked afresh), not an answer to
                # that old head's failure (seen on sy-console-view-requests 12-09: a recheck
                # re-read a stale red and its fix could only answer unrelated-failure; SY-DEC-040
                # P2: a stage is entered only on input it has not seen). The red checks are kept
                # as evidence only: `failed` would ask the fix to reproduce them and to answer
                # unrelated-failure.
                why = (
                    f"red, and the pull request conflicts with its base {target.base}: GitHub "
                    "will not bring it up to date until the base is merged into the branch"
                )
                conflicted = {"finding": CONFLICTED + pull.head, "reason": why, "red_checks": names}
                return Observation("red", {**seen, **named, **conflicted})
        waited = stay.get(BASE_GREEN) if isinstance(stay, Mapping) else None
        if state == "red" and isinstance(waited, Mapping) and waited.get("head") == pull.head:
            # Back from the base-green wait with the base at the commit it was red on (a run
            # there went green) and the head as it was: its failure is the one read before the
            # base went green, not a fresh check's. No fix is sent on it and no check is re-run
            # (SY-DEC-040: rerun 0): the stay waits, and its limit does what it does.
            stale = "red: the head's checks failed before the base went green; no fresh check"
            return _waiting(stale, failed=names, **named, **seen)
        if takes and target.resolver:  # an output-unavailable decision is put to the resolver
            seen = {**seen, "resolver": target.resolver}
        if state == "red":
            red = red or self._red(call, token, target, pull, names)
            if takes and not readable(red["output"]):
                unread = self._unread(call, stay, pull, {**seen, **named, **red})
                if unread.outcome is not None or not call.get("runless"):
                    return unread
                # The look at the limit is the stay's last: its look once more is now, so a
                # head first seen unread there is read again rather than left to a new stay.
                red = self._red(call, token, target, pull, names)
                if not readable(red["output"]):
                    stay = {**stay, UNREAD: unread.detail[UNREAD]}  # what a store would hold
                    return self._unread(call, stay, pull, {**seen, **named, **red})
            return Observation("red", {**seen, **named, **red})
        if state == "pending":
            # In progress: started and not ended. A queued run has not started executing.
            running = sorted(n for n in names if n in ran and ran[n].status == "in_progress")
            if call.get("runless") and call.get("running") and running:
                # At the limit, a run the provider reports in progress is not late: the answer
                # says so, to a stay with a `running` ceiling (its call says so), which waits for
                # it. Any other stay is answered as before, even one with an outcome of the name.
                said = {"waiting": "check run in progress", "running": running}
                return Observation(RUNNING, {**seen, **named, **said})
            if call.get("runless") and not self._port.checks(token, target.repository, pull.head):
                if takes:  # no check run, so no output to read: no fix is sent without one
                    return self._runless(call, pull, seen)
                return Observation("red", {**seen, "finding": NO_RUN + pull.head})
            return _waiting("checks pending" if names else "no check has reported", **seen)
        return Observation("green", {**seen, **named, "checks": names})

    def _on_base(
        self, call: Payload, token: Token, target: Target, names: list[str], output: Any
    ) -> dict[str, Any] | None:
        """The wait on the base when every check the head failed failed on the base branch's
        head too, on the same tests (sy-red-on-base): both reads are readable and name each
        check's failed tests, and every test the head failed failed on the base as well, so a
        head failing a test of its own (or a compiler error with no test named) is not held. None
        when the base is not red on them (or its head cannot be read)."""
        base = base_head(self._port, token, target)
        if base is None:
            return None
        runs = self._port.checks(token, target.repository, base)
        latest = {run.name: run for run in sorted(runs, key=lambda run: run.at)}
        if not names or not all(n in latest and latest[n].failed for n in names):
            return None
        read = getattr(self._port, "failed_output", None)
        said = read(token, target.repository, base, names, call) if read else None
        if not readable(output) or not readable(said):
            return None  # an unread head is the output-unavailable path's, not this one's
        ours, theirs = failed_tests(output), failed_tests(said)
        for name in names:
            # The same check's name is no evidence of the same failure: both reads must name
            # the failed tests, and every one the head failed must have failed on the base.
            if not ours.get(name) or not theirs.get(name) or not ours[name] <= theirs[name]:
                return None
        why = (
            f"the checks {', '.join(names)} failed on the base {target.base} at {base} too: "
            "not this change's failure; no fix is sent, the item waits for the base to go "
            "green, then is brought up to date and checked again"
        )
        return {
            "need": BASE_GREEN,
            "repository": target.repository,
            "base": target.base,
            "base_head": base,
            "base_failed": list(names),
            BASE_LOG: logged(said),  # under `output`: withheld by every release
            "reason": why,
        }

    def _rerun(
        self,
        call: Payload,
        stay: Mapping[str, Any],
        target: Target,
        pull: Pull,
        runs: list[Check],
        seen: dict[str, Any],
        named: dict[str, bool],
    ) -> Observation:
        """A head whose failed checks were all cancelled: each cancelled run not claimed before
        is claimed on the re-run ledger and then asked to re-run (`rerun_job`), the head at most
        `RERUNS_PER_HEAD` times, and the look waits. A run claimed before (asked, refused, or
        sent with no answer read: GitHub may have taken it), or one on a head with its re-runs
        spent, is not asked: the look waits, and the stay's limit and default do what they do.
        Nothing here raises on GitHub's refusal."""
        repository, head = target.repository, pull.head
        kept = self._reruns.kept(repository, head)
        todo: list[Check] = []
        said: list[str] = []
        for run in runs:
            if run.id in kept:
                said.append(self._claimed(run, kept[run.id][1]))
            elif not run.id:
                said.append(f"{run.name}'s run has no id to re-run it by")
            elif len(kept) >= RERUNS_PER_HEAD:
                said.append(self._spent(run))
            else:
                todo.append(run)
        changed = False
        if todo:
            try:
                token = self._port.token(repository, permissions_for(RERUN_WRITES, False))
            except GitHubError as error:
                # Not this change's failure either: no token may re-run (the App's Actions
                # permission), so the stay's limit and default apply as before this re-run.
                said.append(f"no token to re-run it with ({error})")
                todo = []
            for run in todo:
                # Claimed before it is asked: the claim, not the answer, is what keeps another
                # look (at once, after a lost answer, in a retried stay or after a restart)
                # from asking again.
                claim = self._reruns.claim(repository, head, run.id, run.name, RERUNS_PER_HEAD)
                if claim == TAKEN:
                    said.append(RERUN_ASKED.removeprefix("cancelled: "))
                    continue
                if claim == FULL:
                    said.append(self._spent(run))
                    continue
                if claim != CLAIMED:
                    said.append(f"no ledger to keep the re-run of {run.name} in; not re-run")
                    continue
                changed = True
                try:
                    self._port.rerun_job(token, repository, run.id)
                except GitHubError as error:
                    if error.status in RERUN_REFUSED:
                        self._reruns.settle(repository, run.id, REFUSED)
                        said.append(f"GitHub refused the re-run of {run.name} ({error})")
                        said[-1] += "; not retried"
                    else:  # no answer, or one that does not say: GitHub may have taken it
                        said.append(
                            f"the re-run of {run.name} was sent but not answered ({error}); "
                            "not asked again"
                        )
                else:
                    self._reruns.settle(repository, run.id, ASKED)
                    said.append(RERUN_ASKED.removeprefix("cancelled: "))
            kept = self._reruns.kept(repository, head)
        text = json.dumps(
            {str(run): list(about) for run, about in sorted(kept.items())},
            sort_keys=True,
            separators=(",", ":"),
        )
        count = self._count(call, RERUNS, head, text) if changed else None
        if count is None:
            before = stay.get(RERUNS)
            count = 0
            if isinstance(before, Mapping) and before.get("head") == head:
                with suppress(TypeError, ValueError):
                    count = max(0, int(before.get("count") or 0))
            count += changed
        why = "cancelled: " + "; ".join(dict.fromkeys(said))
        return _waiting(
            why,
            **seen,
            **named,
            cancelled=[run.name for run in runs],
            rerun=sorted(run for run, (_, status) in kept.items() if status != REFUSED),
            **{RERUNS: {"head": head, "count": count, "said": text}},
        )

    @staticmethod
    def _claimed(run: Check, status: str) -> str:
        if status == REFUSED:
            return f"GitHub refused the re-run of {run.name} (run {run.id}); not retried"
        if status == CLAIMED:
            return f"the re-run of {run.name} (run {run.id}) was sent before; not asked again"
        return RERUN_ASKED.removeprefix("cancelled: ")

    @staticmethod
    def _spent(run: Check) -> str:
        return f"this head was re-run {RERUNS_PER_HEAD} times already; {run.name} not re-run again"

    def _keep(self, repository: str, pull: Pull, runs: list[Check]) -> None:
        """What the head's wanted checks took, those that have ended: kept, so the next item of
        the repository is given a checking limit they fit in. A store that fails does not stop
        the look."""
        done = [run for run in runs if run.seconds is not None]
        if done:
            with suppress(Exception):
                self._durations(repository, pull.base, pull.head, done)

    def _runless(self, call: Payload, pull: Pull, seen: dict[str, Any]) -> Observation:
        """A head no check run started for, at the limit, on a stay that takes output-unavailable:
        it has no failed check whose output a fix could see, a fault of the pipeline."""
        why = (
            f"no check run started for head {pull.head} by the checking limit, so there is no "
            "output of a failed check to read: a fault of the pipeline, not the change; no fix "
            "is sent"
        )
        return Observation(
            OUTPUT_UNAVAILABLE,
            {
                **seen,
                "finding": NO_RUN + pull.head,
                "failed": [],
                "cause": OUTPUT_UNAVAILABLE,
                "fault": "pipeline",
                "reason": why,
            },
        )

    def _unread(
        self, call: Payload, stay: Mapping[str, Any], pull: Pull, red: dict[str, Any]
    ) -> Observation:
        """A red head whose output was not read: looked at again, then output-unavailable."""
        said = str(red["output"])[:200] if isinstance(red["output"], str) else "no log was read"
        looks = self._count(call, UNREAD, pull.head, said)
        if looks is None:  # no store: the stay's detail as the call carries it, plus this look
            looks, before = 1, stay.get(UNREAD)
            if isinstance(before, Mapping) and before.get("head") == pull.head:
                with suppress(TypeError, ValueError):
                    looks += max(0, int(before.get("count") or 0))
        if looks < UNREAD_LOOKS:
            return _waiting(
                "red, but the failed checks' output was not read; it is read again next",
                **{key: red[key] for key in ("pull", "head", "failed", "finding") if key in red},
                **{UNREAD: {"head": pull.head, "count": looks, "said": said}},
            )
        why = (
            f"the CI adapter could not read the output of the failed checks "
            f"{', '.join(red['failed'])} on head {pull.head} in {looks} looks: a fault of the "
            "pipeline, not the change; no fix is sent"
        )
        return Observation(
            OUTPUT_UNAVAILABLE,
            {**red, "cause": OUTPUT_UNAVAILABLE, "fault": "pipeline", "reason": why},
        )


def observe_external_merge(
    port: GitHub, target: Target, branch: str, head: str, checked: Mapping[str, Any]
) -> Payload | None:
    """Read the exact pull request accepted by CI, using only a pull-request read token."""
    number, checks = checked.get("pull"), checked.get("checks")
    if (
        checked.get("head") != head
        or type(number) is not int
        or number <= 0
        or not isinstance(checks, list)
        or not all(name in checks for name in target.checks or ())
    ):
        return None
    token = port.token(target.repository, {"pull_requests": "read"})
    pull = port.pull(token, target.repository, number)
    if (
        not pull.merged
        or pull.open
        or pull.number != number
        or pull.base != target.base
        or pull.base_repository != target.repository
        or pull.head_ref != branch
        or pull.head_repository != target.repository
        or pull.head != head
        or not isinstance(pull.merge_sha, str)
        or not HEAD.fullmatch(pull.merge_sha)
    ):
        return None
    return Observation(
        "merged", {"pull": number, "head": head, "sha": pull.merge_sha, "source": "external"}
    ).reply()


def _merged_trees(
    port: GitHub, token: Token, repository: str, was: str, ours: str, theirs: str, made: str
) -> bool:
    """Whether the tree `made` is exactly the three-way merge of `ours` and `theirs` from their
    merge base `was` (tree shas). Every entry is compared whole: its object and its mode, so
    a flipped executable bit or a file turned into a link is a change. An entry only one side
    changed must come out as that side has it; one both sides changed alike, as both have it;
    a directory both changed is compared inside; a file both changed must be the clean line
    merge of the two (`_merge_lines`). Anything else (a conflict, a rename git followed,
    a tree GitHub cuts short) is not the merge: what cannot be shown to be one goes back to
    review."""

    def listed(sha: str | None) -> dict[str, Entry]:
        if sha is None:
            return {}
        found = port.tree(token, repository, sha)
        if found is None:
            raise LookupError(sha)
        return found

    def level(was: str | None, ours: str, theirs: str, made: str) -> bool:
        w, o, t, m = listed(was), listed(ours), listed(theirs), listed(made)
        names = w.keys() | o.keys() | t.keys() | m.keys()
        return all(entry(w.get(n), o.get(n), t.get(n), m.get(n)) for n in sorted(names))

    def entry(w: Entry | None, o: Entry | None, t: Entry | None, m: Entry | None) -> bool:
        if o == t or w == t:
            return m == o
        if w == o:
            return m == t
        if o is None or t is None or m is None:
            return False  # removed on one side, changed on the other: a conflict
        if o.kind == t.kind == m.kind == "tree":
            return level(w.sha if w and w.kind == "tree" else None, o.sha, t.sha, m.sha)
        if not o.kind == t.kind == m.kind == "blob" or (w is not None and w.kind != "blob"):
            return False
        before = w.mode if w else None  # the modes merge as the entries do
        mode = t.mode if o.mode == before else o.mode  # the side that changed it, if one did
        if t.mode not in (before, mode) or m.mode != mode:
            return False
        if SYMLINK in (o.mode, t.mode, m.mode):
            return False  # a link's target is not merged line by line
        text = _merge_lines(
            port.blob(token, repository, w.sha) if w else b"",
            port.blob(token, repository, o.sha),
            port.blob(token, repository, t.sha),
        )
        return text is not None and text == port.blob(token, repository, m.sha)

    try:
        return level(was, ours, theirs, made)
    except LookupError:
        return False


def _merge_lines(was: bytes, ours: bytes, theirs: bytes) -> bytes | None:
    """The clean three-way merge of a file's lines, as diff3 makes it; None on a conflict
    (both sides changed the same lines, or lines with none unchanged between them)."""
    o, a, b = (each.splitlines(keepends=True) for each in (was, ours, theirs))
    kept_a = SequenceMatcher(None, o, a, autojunk=False).get_matching_blocks()
    kept_b = SequenceMatcher(None, o, b, autojunk=False).get_matching_blocks()
    # The runs of `was` lines both sides kept: (start in was, in ours, in theirs, length).
    stable: list[tuple[int, int, int, int]] = []
    i = j = 0
    while i < len(kept_a) and j < len(kept_b):
        (ao, aa, al), (bo, bb, bl) = kept_a[i], kept_b[j]
        start, end = max(ao, bo), min(ao + al, bo + bl)
        if start < end:
            stable.append((start, aa + start - ao, bb + start - bo, end - start))
        if ao + al < bo + bl:
            i += 1
        else:
            j += 1
    stable.append((len(o), len(a), len(b), 0))
    merged: list[bytes] = []
    po = pa = pb = 0
    for so, sa, sb, length in stable:
        was_part, ours_part, theirs_part = o[po:so], a[pa:sa], b[pb:sb]
        if ours_part == theirs_part or theirs_part == was_part:
            merged += ours_part
        elif ours_part == was_part:
            merged += theirs_part
        else:
            return None
        merged += o[so : so + length]
        po, pa, pb = so + length, sa + length, sb + length
    return b"".join(merged)


class MergeAdapter(_Adapter):
    """The `merge-adapter` owner of `merging`.

    Nothing waits here on what cannot clear by itself: new commits answer `moved` (back to
    checking and review); what only a change can clear, `conflict` with a finding the same on
    every look (SY-DEC-034), and a red head's check output as checking gives it to the fix.
    """

    def __init__(
        self,
        port: GitHub,
        target_of: TargetLookup,
        *,
        method: str = "squash",
        count: Count = lambda call, key, head, said: None,
        reviewed_of: Callable[[str, str], str | None] | None = None,
    ) -> None:
        super().__init__(port, target_of)
        self._method, self._count = method, count
        # The commit the item's last review gave its verdict on, read from the item's record
        # (trust T2), not from the stay: after a fix the stay's head is the fix's, not reviewed.
        self._reviewed_of = reviewed_of

    def _update(self, call: Payload, token: Token, repository: str, pull: Pull) -> bool:
        """A branch update, with the refusal count reset when it is requested: a response
        that comes late cannot leave a streak from before it."""
        self._count(call, REFUSALS, pull.head, None)
        return self._updated(token, repository, pull)

    def _stuck(self, why: str, **seen: Any) -> Observation:
        return Observation("conflict", {**seen, "finding": why})

    def _unmergeable(
        self, call: Payload, stay: Mapping[str, Any], pull: Pull, seen: dict[str, Any]
    ) -> Observation:
        """Green checks, and GitHub calls the pull request `blocked`: looked at again,
        since GitHub may not have recomputed it since the last check completed; only
        UNMERGEABLE_LOOKS looks on one head are a finding (`conflict`)."""
        said = str(pull.mergeable_state)
        looks = self._count(call, UNMERGEABLE, pull.head, said)
        if looks is None:  # no store: the stay's detail as the call carries it, plus this look
            looks, before = 1, stay.get(UNMERGEABLE)
            if isinstance(before, Mapping) and before.get("head") == pull.head:
                with suppress(TypeError, ValueError):
                    looks += max(0, int(before.get("count") or 0))
        if looks < UNMERGEABLE_LOOKS:
            return _waiting(
                f"checks green, but GitHub does not merge yet ({said}); it is read again next",
                **seen,
                **{UNMERGEABLE: {"head": pull.head, "count": looks, "said": said}},
            )
        return self._stuck(f"GitHub will not merge: {said}", **seen)

    def _reviewed(
        self, token: Token, repository: str, pull: Pull, reviewed: Any, signed: bool = False
    ) -> bool:
        """Whether the head is the reviewed commit, or the reviewed commit with only merges of
        the base branch on top: a moved base does not ask for another review (3.6). `signed`
        (trust T2): only merges GitHub made, a branch update's, count as merges of the base; a
        merge a worker pushed can hold any change, and is reviewed."""
        sha = pull.head
        for _ in range(BASE_MERGES):
            if sha == reviewed or not isinstance(reviewed, str):
                break
            parents = self._port.parents(token, repository, sha)
            if len(parents) != 2:
                return False
            if not self._port.on_branch(token, repository, pull.base, parents[1]):
                return False
            if signed and not self._port.made_by_github(token, repository, sha):
                return False
            if signed and not self._clean_merge(token, repository, sha, parents):
                return False
            sha = parents[0]
        return bool(sha == reviewed)

    def _clean_merge(
        self, token: Token, repository: str, merge: str, parents: Sequence[str]
    ) -> bool:
        """Whether the merge's tree is its first parent merged with its second (the base) and
        nothing else. GitHub signs a merge it made for a person too (a conflict resolved on the
        web), and that can hold any change. The trees are compared whole, entry by entry with
        its mode (`_merged_trees`); what cannot be read whole is a change (back to review)."""
        ours, theirs = parents[0], parents[1]
        was = self._port.merge_base(token, repository, ours, theirs)
        if was is None:
            return False
        roots = [self._port.tree_of(token, repository, sha) for sha in (was, ours, theirs, merge)]
        return _merged_trees(self._port, token, repository, *roots)

    def _look(
        self, call: Payload, target: Target, token: Token, pull: Pull, seen: dict[str, Any]
    ) -> Observation:
        repository = target.repository
        stay = call.get("detail") or {}
        # A table whose merging takes `unreviewed` (T2) merges only the commit its last review
        # saw, or that commit with merges of the base alone on top; anything else is reviewed
        # again, for its own diff. An older table goes on reading the stay's head, as before.
        takes = stay.get("outcomes")
        checked = isinstance(takes, list) and UNREVIEWED in takes and self._reviewed_of is not None
        if checked:
            assert self._reviewed_of is not None
            reviewed = self._reviewed_of(str(call["tenant"]), str(call["item"]))
        else:
            reviewed = stay.get("head")
        seen = {**seen, "reviewed": reviewed}
        if pull.merged:
            return Observation("merged", {**seen, "sha": pull.merge_sha})
        if not self._reviewed(token, repository, pull, reviewed, signed=checked):
            if checked:
                since = {"since": reviewed} if isinstance(reviewed, str) else {}
                return Observation(UNREVIEWED, {**seen, **since})
            return Observation("moved", seen)
        if pull.mergeable is False:
            return self._stuck(f"merge conflict with {pull.base}", **seen)
        if pull.mergeable is None or pull.mergeable_state == "unknown":
            return _waiting("GitHub has not said yet whether it merges", **seen)
        behind = pull.mergeable_state == "behind"
        # The refusals counted before this look; none once it requests a branch update at all.
        before = stay.get(REFUSALS)
        if behind or call.get("action") == UPDATE_BRANCH_ACTION:
            before = {"head": pull.head, "count": 0}
            if self._update(call, token, repository, pull):
                return _waiting("branch updated from its base", **seen)
            if behind:
                return _waiting("branch update under way", **seen)
        state, names, named = self._checks(token, target, pull)
        if state == "red":
            return Observation(
                "conflict", {**seen, **named, **self._red(call, token, target, pull, names)}
            )
        if state == "pending":
            return _waiting("checks pending on the head to merge", **seen)
        if pull.mergeable_state == BLOCKED:
            return self._unmergeable(call, stay, pull, seen)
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
            if now is None or now.head != pull.head:
                return _waiting("the head moved under the merge", **seen)
            # The same head refused: the next look starts over. Only REFUSED_LIMIT refusals of it in
            # a row, no branch update between, are a finding; counted by the stay (`count`), or
            # without a store from the call's detail, plus this refusal.
            count = self._count(call, REFUSALS, pull.head, error.said)
            if count is None:
                count = 0
                if isinstance(before, Mapping) and before.get("head") == pull.head:
                    with suppress(TypeError, ValueError):
                        count = max(0, int(before.get("count") or 0))
                count += 1
            refusals = {REFUSALS: {"head": pull.head, "count": count, "said": error.said}}
            if count >= REFUSED_LIMIT:
                # The same finding on every look, however many refusals the stay has counted.
                refusals[REFUSALS]["count"] = REFUSED_LIMIT
                return self._stuck(f"merge refused: {error.said}", **seen, **refusals)
            return _waiting(
                "merge refused; the pull request is read again next", **seen, **refusals
            )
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
        declared = lane.repositories.get(need.name) if need.kind == REPOSITORY else None
        if declared is None:
            return ProbeResult(False, f"lane {lane.name} declares no repository for {need.text}")
        wanted = permissions_for({"contents": "write"}, declared.workflow_files)
        ref = self._prefix + self._unique()
        try:
            token = self._port.token(need.name, wanted)
            short = sorted(k for k, level in wanted.items() if token.permissions.get(k) != level)
            if short:
                return ProbeResult(False, f"the token for {need.name} lacks {', '.join(short)}")
            heads = self._port.refs(token, need.name, "heads")
            if not heads:
                return ProbeResult(False, f"{need.name} has no branch to point a scratch ref at")
            self._port.create_ref(token, need.name, ref, heads[0].sha)
        except GitHubError as error:
            return ProbeResult(False, str(error))
        try:
            self._port.delete_ref(token, need.name, ref)
        except GitHubError as error:
            return ProbeResult(False, f"pushed {ref} but could not delete it: {error}")
        return ProbeResult(True, f"pushed and deleted {ref} in {need.name}")
