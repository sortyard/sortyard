"""The GitHub port, and the three things a lane runs on it (HARNESS-V3 sections 3.1, 3.3).

`GitHub` is the port: mint an installation token scoped to one repository with named permissions and
revoke one, find and open the pull request of a branch, read the required checks of a base branch
and the check runs of a head commit, update a pull request branch, merge with the head commit
matched, add, edit and find a comment, read a commit's parents and whether a commit is on a
branch, and list, create and delete refs. `HttpGitHub` is the real client
(standard library HTTP, the App's JSON web token signed with `cryptography`: SY-DEC-008).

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
  Where the base requires a merge queue (branch protection or a ruleset: GraphQL
  `isMergeQueueEnabled`), the green approved head is enqueued (`enqueuePullRequest`, its head
  matched) instead, and the stay waits until GitHub reports the pull request merged; an ejection
  answers `moved` (back to the checks) naming the merge group's failed check, and a second
  ejection of the same head, or a removal that is no ejection (by hand), `no-progress`, for a
  person; asked at the merging limit, a head still in the queue is `running` (sy-merge-queue-v2).
  The enqueue alone uses a token that may write the queue (QUEUE_WRITES); no branch update is
  asked on the queue path.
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
time by its branch name, `sy/<item id>@a<admission>` (`branch_of`: the admission's sequence
number, so no admission pushes to a branch an earlier one's pull request is on; an item that
has pushed keeps the branch its latest push record names; `PushAdapter` opens the pull request
of a pushed head: sy-branch-reuse-after-merge).

A token is never printed or returned in an error: `Token` hides its value from `repr`, and a
`GitHubError` carries only the status, the method, the path and GitHub's own message.
"""

from __future__ import annotations

import base64
import email.utils
import functools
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
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, ClassVar, Protocol, TypeVar

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from sortyard.kernel.capabilities import REPOSITORY, Lane, Need
from sortyard.kernel.item import APPROVED as APPROVED_HEAD
from sortyard.kernel.item import (
    BASE_LOG,
    BASE_MERGED_FROM,
    ENDED,
    HEAD,
    LIMIT_STATUS,
    MERGE_QUEUE,
    NO_PROGRESS,
    OUTPUT_UNAVAILABLE,
    QUEUED_OUTCOME,
    RED_ON_BASE,
    RUNNING,
    UNREVIEWED,
    Payload,
    logged,
)
from sortyard.kernel.item import MERGE_OWNER as MERGE_OWNER  # the owner this module is
from sortyard.kernel.preflight import ProbeResult
from sortyard.kernel.store import legacy_branch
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
# How many check suites' workflows the CI adapter keeps (`CiAdapter._workflows`).
SUITES = 1024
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
# A required check whose only failed steps are GitHub infrastructure steps (sy-hiccups-infra-steps,
# seen on rove-1755 run 49402073780: only actions/upload-artifact failed) is re-run as a cancelled
# one is, on the same ledger and limits, and the look waits with `INFRA_ASKED`. Only on GitHub's
# evidence (`hiccup`): the failed attempt ran the change's own workflow file, every failed step
# is one of `INFRA_ACTIONS`, and every other step of the job succeeded with no continue-on-error.
INFRA = "infrastructure"
# The checking stay's detail key naming the registered flaky tests a red head failed on, each
# with its strikes, quarantine and fix ticket (sy-flake-two-strikes-v2, `CiAdapter._flaky`).
FLAKY = "flaky"
# The wait of a look whose head would be green while a quarantined test's fix ticket is still
# owed (its filing failed): the next look files it (`CiAdapter._file_flake_tickets`).
OWED = "flaky: a quarantined test's fix ticket is not filed yet; filed on the next look"
INFRA_ASKED = "infrastructure: re-run requested"
INFRA_ACTIONS = re.compile(
    r"actions/(checkout|upload-artifact|cache(/save|/restore)?|setup-[\w.-]+)@\S+"
)
# The events whose workflow run reads its workflow file at the commit the run reports
# (`head_sha`, GITHUB_SHA): a push. A pull_request run reads it from GitHub's merge of the head
# with the base at the time (GITHUB_SHA is that merge, which no REST reply names), and a
# pull_request_target run from the base: neither proves the change's own revision ran.
OWN_REVISION_EVENTS = frozenset({"push"})
# What a token reading the evidence asks for.
EVIDENCE_READS: Mapping[str, str] = {"actions": "read", "contents": "read"}
# The `mergeable_state` values GitHub gives a pull request it would merge now.
MERGEABLE_STATES = frozenset({"clean", "unstable", "has_hooks"})
SCRATCH_PREFIX = "refs/heads/sortyard-probe/"
CHECKS_FAILED = "checks failed: "
# The fix brief's CI section (sy-fix-brief-carries-ci-failures, `CiAdapter.head_failures`): what
# it says when the head has no finished run, and its caps (test ids, job names per list, and the
# characters of each).
NO_FINISHED_RUN = "no finished CI run on the head "
CI_TESTS = 50
CI_JOBS = 30
CI_TEXT = 300
#: A failed aggregate check's `failure` lists, under this key, each failed job read behind it
#: with its own failed steps (`job`, `job_id`, `failed_steps`): a job behind it that failed at
#: a lint step beside pytest is not a flake (sy-flake-two-strikes-v2).
BEHIND_STEPS = "behind_failed_steps"
#: A read failed check's `failure` says, under this key, true only when its `failed_tests` is every
#: test the check failed: each log behind it read whole, its count read, and none left out for
#: room (sy-ci-adapter-sharded-jobs). A partial list is no evidence that a head failed nothing of
#: its own.
EVERY_TEST = "every_test"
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
# What reading a pull request's head and its checks asks for: read only.
HEAD_READS: Mapping[str, str] = {"contents": "read", "pull_requests": "read", "checks": "read"}
# A fix's no-change on a head whose required checks have passed since it was sent
# (sy-no-change-green-to-review): the item goes on to its review with that head, no decision.
# Only a stay whose table takes the outcome (its detail's `outcomes`) is answered so.
CHECKS_GREEN = "checks-green"
# What the adapters that update or merge a pull request ask for.
WRITES: Mapping[str, str] = {"contents": "write", "pull_requests": "write", "checks": "read"}
# What GitHub answers a revocation of a token that is expired or revoked already: done.
REVOKED = frozenset({401, 404})
# The merge queue (sy-merge-queue-v2). Where the base branch's protection or a ruleset requires
# one, GitHub merges only through it: the merge adapter enqueues the approved head (GraphQL
# `enqueuePullRequest`, the head matched) and the item stays merging until GitHub reports the
# pull request merged. The merging stay's detail key holding the head it enqueued
# ({"head", "count", "said"}: `said` the merge group's commit once GitHub names it). A queue
# ejection is a check failure on that merge group (its `merge_group` checks), handled as a red
# check: back to the checks (`moved`), naming the failed check. A second ejection of one head
# (no new commit) is `no-progress`, which the table puts to a person.
QUEUED = "queued"
# The grant GitHub asks of an App that enqueues (sy-merge-queue-v3), named to a person when the
# installation lacks it.
MISSING_GRANT = "merge_queues: write"
QUEUE_SEEN = "queue-removals"  # the removals of the head GitHub had recorded when enqueued
# An operator's removal of the head from the queue, once seen (the store keeps it by item and
# head: sy-merge-queue-retry-reenqueue): the head is never enqueued again.
QUEUE_REMOVED = "queue-removed"
QUEUE_EJECTED = "ejected from the merge queue at head "
GRAPHQL = "/graphql"
# The permission GitHub asks of a token that enqueues (`enqueuePullRequest`): a token Sortyard
# mints for that one call, with the merge adapter's own (WRITES) and this; no other path asks it.
QUEUE_WRITES: Mapping[str, str] = {**WRITES, "merge_queues": "write"}
# The removals from the queue that are an ejection (GitHub's `RemovedFromMergeQueueEvent.reason`,
# its words read without case or spacing): a failed merge_group check, or a conflict in the queue.
# Any other removal (by hand, the head or the base moved, the queue cleared) is not a red check.
EJECTED_BY = ("CHECK", "STATUS", "CONFLICT")
# The pull request's head changes in its timeline (a pushed commit, a force push) and its
# removals from the queue: a removal belongs to the head the last change before it left, since
# GitHub's `beforeCommit` may name the merge group's commit instead of the head.
QUEUE_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) {"
    " repository(owner: $owner, name: $name) { pullRequest(number: $number) {"
    " id isMergeQueueEnabled merged headRefOid mergeCommit { oid }"
    " mergeQueueEntry { state headCommit { oid } }"
    " timelineItems(last: 100, itemTypes:"
    " [PULL_REQUEST_COMMIT, HEAD_REF_FORCE_PUSHED_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]) {"
    " nodes { __typename"
    " ... on PullRequestCommit { commit { oid } }"
    " ... on HeadRefForcePushedEvent { afterCommit { oid } }"
    " ... on RemovedFromMergeQueueEvent { reason beforeCommit { oid } } } } } } }"
)
ENQUEUE_MUTATION = (
    "mutation($id: ID!, $head: GitObjectID!) {"
    " enqueuePullRequest(input: {pullRequestId: $id, expectedHeadOid: $head}) {"
    " mergeQueueEntry { state headCommit { oid } } } }"
)
# How many merges of the base on top of the reviewed commit are followed before giving up (a
# stay of a table before level 9, which the merge gate does not record).
BASE_MERGES = 10
_Read = TypeVar("_Read")


def base_merges(
    port: GitHub, token: Token, repository: str, base: str, sha: str, until: Any = None
) -> Iterator[str]:
    """The commits `sha` is with only merges of the base branch on top, nearest first: while a
    commit has two parents and its second is on `base`, its first parent, up to `BASE_MERGES`
    of them, stopping at `until` (the rule `MergeAdapter._reviewed` holds: a moved base is not
    new work). None when `sha` is no merge of the base. Each is yielded once GitHub has shown
    it, so a read that fails deeper keeps what was shown before it."""
    for _ in range(BASE_MERGES):
        if sha == until:
            return
        parents = port.parents(token, repository, sha)
        if len(parents) != 2 or not port.on_branch(token, repository, base, parents[1]):
            return
        sha = parents[0]
        yield sha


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
    #: The check suite it ran in (0: not known): one workflow run of GitHub Actions is one suite,
    #: so the jobs of one CI run share it (sy-ci-adapter-sharded-jobs).
    suite: int = 0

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
class Attempt:
    """The evidence for one failed attempt of a check run (sy-hiccups-infra-steps), read from
    GitHub: the Actions job the run is (its steps as GitHub reported them), the workflow run it
    was part of (its event, the commit it ran on, its workflow file), and that workflow file's
    text at the commit the run ran on."""

    job: int
    name: str
    head: str  # the commit the job ran on (head_sha)
    status: str
    conclusion: str | None
    steps: tuple[tuple[str, str | None], ...]  # (name, conclusion) as GitHub reported them
    run: int  # the workflow run's id
    event: str  # the workflow run's event
    run_head: str  # the commit the workflow run ran on
    path: str  # the workflow file the run read
    workflow: Any  # that file at `run_head`, parsed (None: it does not parse as YAML)


@dataclass(frozen=True)
class Queue:
    """A pull request as its base branch's merge queue sees it: whether the base requires a
    queue (`enabled`), the pull request's node id, its queue entry's state and merge group
    commit while it is in the queue (else None), whether it is merged (and its merge commit),
    the head GitHub read it at, and each removal from the queue since that head became the
    head, oldest first, as (the commit GitHub names, GitHub's reason)."""

    enabled: bool
    id: str
    entry: str | None = None
    group: str | None = None
    removed: tuple[tuple[str, str], ...] = ()
    merged: bool = False
    merge_sha: str | None = None
    head: str | None = None

    def ejections(self) -> list[tuple[str, str]]:
        """The removals of the head that were ejections (a failed check, a conflict)."""
        return [(sha, why) for sha, why in self.removed if ejection(why)]


def ejection(reason: str) -> bool:
    """Whether GitHub's reason for a removal from the queue is an ejection (EJECTED_BY)."""
    said = re.sub(r"[^A-Z]", "", reason.upper())
    return any(word in said for word in EJECTED_BY)


def _oid(node: Any, key: str) -> str | None:
    oid = ((node or {}).get(key) or {}).get("oid") if isinstance(node, Mapping) else None
    return oid if isinstance(oid, str) else None


def _queue(pull: Mapping[str, Any]) -> Queue:
    entry = pull.get("mergeQueueEntry")
    removed: list[tuple[str, str]] = []
    for node in (pull.get("timelineItems") or {}).get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        if "reason" in node or node.get("__typename") == "RemovedFromMergeQueueEvent":
            removed.append((_oid(node, "beforeCommit") or "", str(node.get("reason") or "")))
        elif _oid(node, "commit") or _oid(node, "afterCommit"):
            removed = []  # a new head: the removals before it were of another head
    head = pull.get("headRefOid")
    return Queue(
        enabled=bool(pull["isMergeQueueEnabled"]),
        id=str(pull["id"]),
        entry=None if entry is None else str(entry["state"]),
        group=_oid(entry, "headCommit"),
        removed=tuple(removed),
        merged=pull.get("merged") is True,
        merge_sha=_oid(pull, "mergeCommit"),
        head=head if isinstance(head, str) else None,
    )


@dataclass(frozen=True)
class Ref:
    name: str  # fully qualified: refs/heads/main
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

    def comment(self, token: Token, repository: str, number: int, body: str) -> int:
        """Add a comment to the pull request (an issue comment); its id."""
        ...

    def edit_comment(self, token: Token, repository: str, comment: int, body: str) -> None:
        """Write the whole body of the comment of this id again."""

    def find_comment(
        self, token: Token, repository: str, number: int, marker: str, known: int | None = None
    ) -> int | None:
        """The id of the pull request's comment `known`, when it is still there; else of the
        first one this App itself made there whose body begins with `marker`. For a comment
        whose create got no answer, or whose edit was answered as if it were gone."""
        ...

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
        # GitHub's GraphQL endpoint: `/graphql` under api.github.com's root, `/api/graphql` on
        # a GitHub Enterprise Server, whose REST root is `/api/v3`.
        self._graphql_base = self._base
        if self._base.endswith("/api/v3"):
            self._graphql_base = self._base[: -len("/v3")]
        self._sleep, self._retries = sleep, retries
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._installations: dict[str, int] = {}
        self._logins: dict[str, str] = {}  # the App's own login, by repository (`_login`)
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
        budget: float | None = None,
    ) -> Any:
        """One call to GitHub. A read (GET) or an installation-token mint that got no answer,
        or an answer of 429 or 5xx (or a 403 that says the rate limit is spent or asks for a
        wait), is tried again within `retries` (Retry-After and x-ratelimit-reset honoured);
        every other write is sent once. When no try is left, the last try's `GitHubError`, as
        a single try raises it. `budget`: seconds the call may take in all, its tries, waits
        and each try's socket timeout alike (none left: an error, no request)."""
        timeout = self._timeout
        policy = self._retries
        if budget is not None:
            if budget <= 0:
                raise GitHubError(0, method, _redacted(path, (bearer,)), "no time left")
            timeout = min(timeout, budget)
            policy = replace(policy, budget=min(policy.budget, budget))
        once = lambda: self._once(method, path, bearer, body, query, timeout)  # noqa: E731
        if not (method == "GET" or (method == "POST" and MINT.fullmatch(path))):
            return _plain(once)
        return retry(once, policy=policy, sleep=self._sleep, clock=self._clock, jitter=self._jitter)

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
        timeout: float | None = None,
    ) -> Any:
        """One try; an error that may pass is raised as `Retryable` around its `GitHubError`."""
        path = urllib.parse.quote(path, safe="/")
        base = self._graphql_base if path == GRAPHQL else self._base
        url = base + path + ("?" + urllib.parse.urlencode(query) if query else "")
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
            with self._opener.open(request, timeout=timeout or self._timeout) as response:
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
            installation, slug = self._read(
                lambda r: (int(r["id"]), r.get("app_slug")), "GET", path, app
            )
            self._installations[repository] = installation
            if slug:
                self._logins[repository] = f"{slug}[bot]"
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
                    int((run.get("check_suite") or {}).get("id") or 0),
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

    def workflow_of(self, token: Token, repository: str, job: int) -> str:
        """The workflow the Actions job `job` (a check run's id) ran in, by its identity: the
        workflow's id (`workflow_id`) its workflow run names, read through the job's run on a
        token that reads Actions. What tells one workflow's check suite from another's on
        another commit (sy-ci-adapter-sharded-jobs), never the display name (`workflow_name`),
        which two workflows may share."""

        def run_of(reply: Any) -> int:
            run = reply["run_id"]
            if isinstance(run, bool) or not isinstance(run, int) or run <= 0:
                raise TypeError("no workflow run")
            return run

        def shape(reply: Any) -> str:
            workflow = reply["workflow_id"]
            if isinstance(workflow, bool) or not isinstance(workflow, int) or workflow <= 0:
                raise TypeError("no workflow id")
            return f"workflow:{workflow}"

        run = self._read(run_of, "GET", f"/repos/{repository}/actions/jobs/{int(job)}", token)
        return self._read(shape, "GET", f"/repos/{repository}/actions/runs/{run}", token)

    def rerun_job(self, token: Token, repository: str, run_id: int) -> None:
        # A write: sent once (`_call`), so the same job is never asked to re-run twice here.
        self._call("POST", f"/repos/{repository}/actions/jobs/{int(run_id)}/rerun", token.value)

    def update_branch(self, token: Token, repository: str, number: int, head: str) -> None:
        path = f"/repos/{repository}/pulls/{number}/update-branch"
        self._call("PUT", path, token.value, body={"expected_head_sha": head})

    def pull(self, token: Token, repository: str, number: int) -> Pull:
        return self._read(_pull, "GET", f"/repos/{repository}/pulls/{number}", token)

    def comment(self, token: Token, repository: str, number: int, body: str) -> int:
        path = f"/repos/{repository}/issues/{number}/comments"
        return self._read(lambda r: int(r["id"]), "POST", path, token, body={"body": body})

    def edit_comment(self, token: Token, repository: str, comment: int, body: str) -> None:
        path = f"/repos/{repository}/issues/comments/{comment}"
        self._call("PATCH", path, token.value, {"body": body})

    def _login(self, repository: str) -> str:
        """The login this App comments under on a repository (its slug and `[bot]`), as `token`
        read it with the installation."""
        if repository not in self._logins:
            app, path = Token(self._app_token(), "", {}), f"/repos/{repository}/installation"
            slug = self._read(lambda r: str(r["app_slug"]), "GET", path, app)
            self._logins[repository] = f"{slug}[bot]"
        return self._logins[repository]

    def find_comment(
        self, token: Token, repository: str, number: int, marker: str, known: int | None = None
    ) -> int | None:
        login = self._login(repository)

        def shape(reply: Any) -> tuple[int, list[tuple[int, bool]]]:
            return len(reply), [
                (
                    int(each["id"]),
                    (each.get("user") or {}).get("login") == login
                    and str(each.get("body") or "").startswith(marker),
                )
                for each in reply
            ]

        path, page = f"/repos/{repository}/issues/{number}/comments", 1
        ours: list[int] = []
        while True:
            query = {"per_page": 100, "page": page}
            size, found = self._read(shape, "GET", path, token, query=query)
            if known is not None and known in [comment for comment, _ in found]:
                return known
            ours += [comment for comment, own in found if own]
            if size < 100 or (ours and known is None):
                return ours[0] if ours else None
            page += 1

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

    def _graphql(self, token: Token, query: str, variables: Mapping[str, Any]) -> Any:
        """One GraphQL call; GitHub's `errors` (answered with 200) are a `GitHubError`: a 422
        (a refusal) only when the reply carries no data at all, every field of it null, and no
        error is of a field below a root field; a partial reply (`errors` beside a field GitHub
        did answer, or of a field below one it ran: a mutation it took, say) is no refusal, and
        is a 0 (the answer does not say what happened)."""
        body = {"query": query, "variables": dict(variables)}
        reply = self._call("POST", GRAPHQL, token.value, body=body)
        errors = reply.get("errors") if isinstance(reply, Mapping) else None
        if errors:
            first = errors[0] if isinstance(errors, list) and errors else {}
            said = str(first.get("message") if isinstance(first, Mapping) else first)
            known = (token.value, *self._minted.copy())
            # A reply's text, redacted as a REST error's is (`reply`): it may echo a credential
            # this client never held, opaque and of no known shape.
            shown = _redacted(said[:REDACTED_TEXT], known, reply=True)
            data = reply.get("data") if isinstance(reply, Mapping) else None
            # GitHub took part of it (sy-merge-queue-retry-reenqueue, review run 6 finding 0):
            # an `enqueuePullRequest` it accepted, with an error in a field of its answer, is
            # not read as a refusal, which would clear the head's saved enqueue.
            answered = isinstance(data, Mapping) and any(v is not None for v in data.values())
            # A field error below a root field (its path longer than that field) means GitHub
            # ran the root field's resolver, the mutation taken: a non-null field's error nulls
            # its parents up to the root (`{"enqueuePullRequest": null}`), and that is no
            # refusal either. Only errors of the root field itself, or of no field, refuse, and
            # a reply with no `data` at all (a request GitHub never executed) always does.
            below = "data" in reply and any(
                isinstance(each, Mapping)
                and isinstance(each.get("path"), list)
                and len(each["path"]) > 1
                for each in (errors if isinstance(errors, list) else [])
            )
            garbled = data is not None and not isinstance(data, Mapping)
            status = 0 if answered or below or garbled else 422
            raise GitHubError(status, "POST", GRAPHQL, shown[:300])
        if not isinstance(reply, Mapping) or not isinstance(reply.get("data"), Mapping):
            raise GitHubError(0, "POST", GRAPHQL, "the reply does not have the shape")
        return reply["data"]

    def merge_queue(self, token: Token, repository: str, number: int) -> Queue:
        """The pull request as the merge queue of its base sees it (GraphQL)."""
        owner, _, name = repository.partition("/")
        data = self._graphql(token, QUEUE_QUERY, {"owner": owner, "name": name, "number": number})
        try:
            return _queue(data["repository"]["pullRequest"])
        except (KeyError, TypeError, AttributeError):
            raise GitHubError(0, "POST", GRAPHQL, "the reply does not have the shape") from None

    def enqueue(self, token: Token, repository: str, pull_id: str, head: str) -> Queue:
        """Add the pull request to its base's merge queue, its head matched (GraphQL
        `enqueuePullRequest`); its entry's state and merge group commit as GitHub answers."""
        data = self._graphql(token, ENQUEUE_MUTATION, {"id": pull_id, "head": head})
        try:
            entry = data["enqueuePullRequest"]["mergeQueueEntry"]
            return _queue({"id": pull_id, "isMergeQueueEnabled": True, "mergeQueueEntry": entry})
        except (KeyError, TypeError, AttributeError):
            raise GitHubError(0, "POST", GRAPHQL, "the reply does not have the shape") from None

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
    #: The item's branch (`branch_of(item, admission, pushed)`); None: `branch_of(item)`.
    branch: str | None = None
    #: Its active admission's branch cannot be read from its own push records (`BranchUnknown`):
    #: no branch is guessed, so every look by branch raises it.
    unknown: bool = False

    def branch_of(self, item: str) -> str:
        if self.unknown:
            raise BranchUnknown(item)
        return self.branch or branch_of(item)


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


class Flakes(Protocol):
    """The flake registry (`sortyard.services.flake_registry`): tests registered by exact test
    id per project and repository, with strikes, quarantine and fix ticket
    (sy-flake-two-strikes-v2)."""

    def registered(self, tenant: str, item: str, repository: str, tests: Iterable[str]) -> set[str]:
        """Which of `tests` are registered for the item's project and `repository`."""
        ...

    def quarantined(
        self, tenant: str, item: str, repository: str, tests: Iterable[str]
    ) -> set[str]:
        """Which of `tests` are registered and quarantined."""
        ...

    def strike(
        self, tenant: str, item: str, repository: str, tests: Iterable[str], run_key: str
    ) -> dict[str, dict[str, Any]]:
        """One strike on each of `tests`, once per `run_key`; each row as it is after."""
        ...

    def file_tickets(self, tenant: str, item: str, repository: str) -> dict[str, str]:
        """A fix ticket for each quarantined test with none (after the strike's commit)."""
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


#: Why an item stops when its active admission pushed and its latest push record names no
#: branch (written before records named it): its branch is never guessed, so a person restarts
#: it. Nothing is pushed or reset, so no commit is lost.
BRANCH_UNKNOWN = "branch of this admission unknown after upgrade"


class BranchUnknown(Exception):
    """The item's active admission pushed, and its latest push record names no branch."""

    def __init__(self, item: str) -> None:
        super().__init__(f"{BRANCH_UNKNOWN} (item {item}): a person restarts it")
        self.item = item


def branch_of(item: str, admission: int | None = None, pushed: str | None = None) -> str:
    """The branch an item's change is pushed to; its pull request is found by this name.

    `pushed`: the branch the item's own latest push record names (`ItemSpec.pushed`). An item
    that has pushed keeps exactly that branch, so nothing changes under an active item on an
    upgrade; '' (its latest record names none) raises `BranchUnknown`, never a guess.
    Otherwise it is named for the item's admission (`admission`, its sequence number:
    `ItemSpec.admission`), `sy/<item>@a<admission>`, so an item admitted again never pushes to
    the branch of an earlier admission's pull request, merged or closed
    (sy-branch-reuse-after-merge). No item id holds `@` and none of the earlier names starts
    `sy/`, so no other item's branch, of now or of before, ever has that name. None: no
    admission known (a test's stand-in), the one name there was before, `sortyard/<item>`."""
    if pushed == "":
        raise BranchUnknown(item)
    if pushed:
        return pushed
    return legacy_branch(item) if admission is None else f"sy/{item}@a{admission}"


#: The detail key of a look that found no pull request for the item's branch (its name).
NO_PULL = "no_pull"


def refused(error: GitHubError) -> bool:
    """Whether GitHub's answer is a refusal that asking again will not change: a 4xx other than
    a timeout (408), a rate limit (429, or a 403 that says the rate limit is spent). No answer
    (0) and a 5xx may pass."""
    if not 400 <= error.status < 500 or error.status in (408, 429):
        return False
    return "rate limit" not in error.said.lower()


class PushAdapter:
    """The pull request of the item's branch (sy-branch-reuse-after-merge).

    The branch is the admission's own (`branch_of`). After every push, `ensure` opens the
    branch's pull request unless it has one open or merged, so checks run on the head; and
    `look` makes sure a checking stay never waits on a pushed head with no pull request: it
    opens one, or ends the stay with a reason naming the missing pull request."""

    def __init__(self, port: GitHub) -> None:
        self._port = port

    def ensure(
        self,
        repository: str,
        branch: str,
        *,
        base: str,
        title: str,
        body: str,
        token: Token | None = None,
    ) -> None:
        """Open the branch's pull request unless it has one that is open or merged. Finding it
        first, and looking again when GitHub refuses the create, keeps that to one."""
        token = token or self._port.token(
            repository, {"pull_requests": "write", "contents": "read"}
        )

        def there() -> bool:
            found = self._port.find_pull(token, repository, branch)
            return found is not None and (found.open or found.merged)

        if there():
            return
        try:
            self._port.open_pull(
                token, repository, branch=branch, base=base, title=title, body=body
            )
        except GitHubError as error:
            # Refused because another pass opened it a moment ago: then it is there now.
            if error.status != 422 or not there():
                raise

    def look(
        self, adapter: _Adapter, call: Payload, target: Target, *, title: str, body: str
    ) -> Observation:
        """The adapter's look at the stay, and when it found no pull request for the item's
        branch, one opened for it: the stay waits for the next look. When GitHub refuses to open
        one (no such branch, no permission: `refused`), the stay ends now, by its table's failure
        route, with a reason naming the missing pull request; it never waits out its limit for
        one. An answer that may pass (none, a 5xx, a rate limit) waits for the next look."""
        seen = adapter.observe(call)
        branch = seen.detail.get(NO_PULL)
        if seen.outcome is not None or not isinstance(branch, str):
            return seen
        try:
            self.ensure(target.repository, branch, base=target.base, title=title, body=body)
        except GitHubError as error:
            if not refused(error):
                return _waiting(
                    f"no pull request for branch {branch}: {error}", **{NO_PULL: branch}
                )
            return missing_pull(branch, error)
        return _waiting(f"pull request opened for branch {branch}", **{NO_PULL: branch})


def missing_pull(branch: str, error: GitHubError) -> Observation:
    """The stay ends, by its table's failure route, naming the pull request GitHub would not
    open for the pushed head on `branch`."""
    why = f"no pull request for branch {branch}, and GitHub would not open one: {error}"
    return Observation(ENDED, {"reason": why[:500], "route": "failure", NO_PULL: branch})


def _job_candidate(key: object, job: Mapping[str, Any], name: str) -> bool | None:
    """Whether the workflow file's job `key` is the job GitHub reported as `name`: True when
    its display name is certainly `name`, None when it may be (its name has an expression, it
    has a matrix, whose values GitHub adds to the name, or it calls a reusable workflow, whose
    jobs GitHub names `caller / callee`), False when it cannot be."""
    base = job.get("name", key)
    if not isinstance(base, str) or "${{" in base:
        return None  # GitHub's display name is not known here: it may be any name
    if "uses" in job:
        return None if name.startswith(base + " / ") else False
    strategy = job.get("strategy")
    if strategy is not None and not (isinstance(strategy, Mapping) and "matrix" not in strategy):
        may = name == base or (name.startswith(base + " (") and name.endswith(")"))
        return None if may else False
    return name == base


def hiccup(attempt: Attempt, head: str, name: str, job: int) -> tuple[bool, str]:
    """Whether GitHub's evidence proves a failed check run (`name`, job `job`, on the pull
    request's `head`) failed only at GitHub infrastructure steps, and what says so or why not
    (sy-hiccups-infra-steps). It holds only when all of these do, each an allow-list:

    - the attempt is the check's job, completed and failed, and it and its workflow run ran on
      `head`, on an event whose workflow file is the one at that commit (`OWN_REVISION_EVENTS`:
      a pull_request run reads the file from a merge with the base that no API names);
    - exactly one job of that file is certainly the one GitHub reported (`_job_candidate`: a
      job whose display name is not known here, that may be `name`, leaves it unproven);
    - each of its steps is either one of `INFRA_ACTIONS` or a `run` step without
      continue-on-error (an action's own steps, such as a composite's, are not reported, so its
      success is no evidence that what ran inside it succeeded), each with a name GitHub reports
      alone (no expression in it, no two steps of one name);
    - every `run` step is reported, as succeeded; every step reported otherwise than succeeded
      or skipped is reported as failed (`failure`: no conclusion, or any other, is unknown) and
      is one of the `INFRA_ACTIONS` steps (or its post step); and at least one is.

    Anything else, or a file that does not parse, is not proven: the check is red as before."""
    if attempt.job != job or attempt.name != name:
        return False, "the job GitHub gave is not the check's"
    if attempt.status != "completed" or attempt.conclusion != "failure":
        return False, "the job is not a completed failed attempt"
    if attempt.head != head or attempt.run_head != head:
        return False, "the attempt did not run on the pull request's head"
    if attempt.event not in OWN_REVISION_EVENTS:
        return False, f"a {attempt.event} run's workflow revision is not proven to be the head's"
    document = attempt.workflow
    jobs = document.get("jobs") if isinstance(document, Mapping) else None
    if not isinstance(jobs, Mapping):
        return False, f"{attempt.path} at {head} does not parse as a workflow"
    found: list[Mapping[str, Any]] = []
    for key, each in jobs.items():
        if not isinstance(each, Mapping):
            return False, f"job {key} in {attempt.path} is not a mapping"
        candidate = _job_candidate(key, each, name)
        if candidate is None:
            return False, f"job {key} in {attempt.path} may be the job GitHub named {name}"
        if candidate:
            found.append(each)
    if len(found) != 1 or not isinstance(found[0].get("steps"), list):
        return False, f"{attempt.path} at {head} does not have one job named {name} with steps"
    infra: set[str] = set()
    others: list[str] = []
    for step in found[0]["steps"]:
        if not isinstance(step, Mapping):
            return False, f"a step of {name} in {attempt.path} is not a mapping"
        uses, run = step.get("uses"), step.get("run")
        if "uses" in step:
            if not isinstance(uses, str) or not INFRA_ACTIONS.fullmatch(uses.strip()):
                return False, f"a step of {name} uses {uses!r}: what ran inside it is not reported"
            default = f"Run {uses}"
        elif isinstance(run, str) and run.strip():
            default = "Run " + run.strip().splitlines()[0]
        else:
            return False, f"a step of {name} in {attempt.path} neither runs nor uses anything"
        shown = step.get("name", default)
        if not isinstance(shown, str) or "${{" in shown or shown in infra or shown in others:
            return False, f"a step of {name} in {attempt.path} has no name GitHub reports alone"
        if "uses" in step:
            infra.add(shown)
            continue
        if step.get("continue-on-error", False) is not False:
            return False, f"step {shown!r} has continue-on-error: its success is no evidence"
        others.append(shown)
    reported: dict[str, str | None] = {}
    for step_name, conclusion in attempt.steps:
        if step_name in reported:
            return False, f"GitHub reported two steps named {step_name!r}"
        reported[step_name] = conclusion
    for shown in others:
        if reported.get(shown) != "success":
            return False, f"step {shown!r} is not reported as succeeded"
    failed: list[str] = []
    for step_name, conclusion in attempt.steps:
        if conclusion in ("success", "skipped"):
            continue
        if conclusion != "failure":
            return False, f"step {step_name!r} is reported with conclusion {conclusion!r}"
        if step_name in infra or step_name.removeprefix("Post ") in infra:
            failed.append(step_name)
            continue
        return False, f"step {step_name!r} failed and is not a GitHub infrastructure step"
    if not failed:
        return False, "no GitHub infrastructure step failed"
    return True, f"{name} failed only at GitHub infrastructure steps: {', '.join(failed)}"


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


def _enqueued_here(stay: Mapping[str, Any], seen: Mapping[str, Any]) -> bool:
    """Whether a merging stay's look found the head it enqueued in this stay still its to wait
    on (the look holds QUEUED: in the queue, or out of it with no reason yet; sy-merge-queue-v3)."""
    held = seen.get(QUEUED)
    return isinstance(held, Mapping) and bool(held.get("head"))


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
        branch = target.branch_of(call["item"])
        pull = self._port.find_pull(token, target.repository, branch)
        if pull is None:
            return self._stuck(f"no pull request for branch {branch}", **{NO_PULL: branch})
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
        every: list[Check] | None = None,
        wanted_out: list[str] | None = None,
    ) -> tuple[str, list[str], dict[str, bool]]:
        """`green`, `red` or `pending` for the pull request's head, with the checks that say so
        (the failed ones for `red`). The latest run of each name is the one that counts. The
        third is the detail entry saying whether those names are configured (`CHECKS_CONFIGURED`):
        with none configured they are the names GitHub reported for the head's runs. `ran`, when
        given, is filled with the latest run of each wanted name, whatever the head's state.
        With `cancelled`, a head whose failed checks' latest runs were all cancelled is
        `cancelled` (with those checks), not red; one with a check that failed otherwise is red
        on the checks that failed otherwise only. `every`, when given, is filled with every run
        GitHub listed for the head, wanted or not."""
        names = target.checks
        if names is None:
            names = self._port.required_checks(token, target.repository, pull.base) or None
        named = {CHECKS_CONFIGURED: names is not None}
        runs = self._port.checks(token, target.repository, pull.head)
        if every is not None:
            every.extend(runs)
        latest = {run.name: run for run in sorted(runs, key=lambda run: run.at)}
        wanted = sorted(latest if names is None else set(names))
        if wanted_out is not None:
            wanted_out.extend(wanted)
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
    """Whether a red head's `output` (a port's `failed_output`) shows what failed, so a fix can
    see it: a failed check whose log was read and names failed tests is enough
    (sy-ci-readable-failure-not-unavailable: the change is red on them, whatever another failed
    check's read said); otherwise every failed check's log was read, each entry's job was read
    (it has its `failure`) and says something (failed steps or log text). Text alone (not read,
    no room), no entries, an entry that only says why its read failed (GitHub gave no log: 404,
    410), or a read that came back empty, and so one failed check's output read while another's
    was not, are not."""
    checks = output.get("checks") if isinstance(output, Mapping) else None
    if not isinstance(checks, list) or not checks:
        return False
    if any(tests_named(entry) for entry in checks):  # each entry on its own, named or not
        return True
    for entry in checks:
        failure = entry.get("failure") if isinstance(entry, Mapping) else None
        if not isinstance(failure, Mapping):
            return False
        log = entry.get("log")
        said = failure.get("failed_tests") or failure.get("failed_steps")
        if not said and not (isinstance(log, str) and log.strip()):
            return False
    return True


def tests_named(entry: Any) -> set[str]:
    """The failed tests one entry of a read `output` names (none when its log was not read). A
    test read from another job of the check's run (an aggregate check's, which names the job,
    sy-ci-read-jobs-behind-aggregate-check) is that job's: the same test failing in another job
    (another Node version, say) is another failure."""
    failure = entry.get("failure") if isinstance(entry, Mapping) else None
    tests = failure.get("failed_tests") if isinstance(failure, Mapping) else None
    if not isinstance(tests, list):
        return set()
    return {
        json.dumps([str(t["job"]), str(t["test"])]) if "job" in t else str(t["test"])
        for t in tests
        if isinstance(t, Mapping) and t.get("test")
    }


def test_ids(output: Any, names: Sequence[str] = ()) -> dict[str, set[str]]:
    """The ids (`test_id`) of the failed tests each failed check's read `output` names, by check
    (none when unread): a test failing in `pytest (2/4)` and in `full suite` is the same test
    (sy-ci-adapter-sharded-jobs). An entry whose name was left out is
    keyed by its `index` into `names` (the failed list the read was made for), else by the index
    itself, so two such entries never share a key."""
    checks = output.get("checks") if isinstance(output, Mapping) else None
    found: dict[str, set[str]] = {}
    for entry in checks if isinstance(checks, list) else []:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("failure"), Mapping):
            continue
        at, name = entry.get("index"), entry.get("check")
        if not isinstance(name, str):
            whole = isinstance(at, int) and not isinstance(at, bool) and 0 <= at < len(names)
            name = names[at] if whole and isinstance(at, int) else f"#{at}"
        tests = entry["failure"].get("failed_tests")
        found[name] = {
            test_id(t) for t in (tests if isinstance(tests, list) else []) if isinstance(t, Mapping)
        } - {""}
    return found


def every_test(output: Any, names: Sequence[str]) -> bool:
    """Whether a read `output` names every failed test of each of the failed checks `names`
    (`EVERY_TEST`, sy-ci-adapter-sharded-jobs): a check not read, read in part (a log GitHub gave
    no more, a list cut at its cap or for room) or left out of the read (`more`) is not."""
    checks = output.get("checks") if isinstance(output, Mapping) else None
    whole: set[str] = set()
    for entry in checks if isinstance(checks, list) else []:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("failure"), Mapping):
            continue
        name, at = entry.get("check"), entry.get("index")
        if not isinstance(name, str):
            known = isinstance(at, int) and not isinstance(at, bool) and 0 <= at < len(names)
            name = names[at] if known and isinstance(at, int) else f"#{at}"
        if entry["failure"].get(EVERY_TEST) is True:
            whole.add(name)
    return all(name in whole for name in names)


def _flake_failures(
    output: Any, names: Sequence[str]
) -> list[tuple[str, str, str, int | None]] | None:
    """Each failed test a read `output` names, as (check, job it failed in or "", its exact id
    as pytest printed it, the id of the job run it failed in when it was read behind an
    aggregate check), for the flake registry (sy-flake-two-strikes-v2): no job name is added to
    it. None when a failed check names no test; an entry, or a job read behind it, failed at
    more than one step (a lint step beside pytest is not a flake); or an id is not exact: one
    the parser marked `inexact` (its line held more that may have been part of it) or at the
    parser's cut (`CI_TEXT`), which may be longer than read."""
    checks = output.get("checks") if isinstance(output, Mapping) else None
    if not isinstance(checks, list):
        return None
    found: list[tuple[str, str, str, int | None]] = []
    seen: set[str] = set()
    for entry in checks:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("failure"), Mapping):
            return None
        at, name = entry.get("index"), entry.get("check")
        if not isinstance(name, str):
            whole = isinstance(at, int) and not isinstance(at, bool) and 0 <= at < len(names)
            name = names[at] if whole and isinstance(at, int) else f"#{at}"
        failure = entry["failure"]
        steps = failure.get("failed_steps")
        if isinstance(steps, list) and len(steps) > 1:
            return None
        behind = failure.get(BEHIND_STEPS, [])
        if not isinstance(behind, list):
            return None
        for job in behind:
            if not isinstance(job, Mapping) or not isinstance(job.get("failed_steps"), list):
                return None
            if len(job["failed_steps"]) > 1:
                return None
        tests = failure.get("failed_tests")
        if not isinstance(tests, list) or not tests:
            return None
        for test in tests:
            if not isinstance(test, Mapping) or not isinstance(test.get("test"), str):
                return None
            if not test["test"] or len(test["test"]) >= CI_TEXT or test.get("inexact"):
                return None
            error = str(test.get("error") or "")
            if "[" in test["test"] and ("]" in error or len(error) >= CI_TEXT):
                # The error may be the rest of the id: it holds a `]`, or it is at the parser's
                # cut, past which one may have been (a read kept from before #550, whose parser
                # clipped it there and marked nothing inexact; finding flake-id-not-exact).
                return None
            job_id = test.get("job_id")
            if "job" in test and (not isinstance(job_id, int) or isinstance(job_id, bool)):
                return None  # a job read behind an aggregate check, not pinned by its run id
            found.append((name, str(test.get("job") or ""), test["test"], job_id))
        seen.add(name)
    return found if seen == set(names) else None


def ci_suites(
    runs: Sequence[Check], wanted: Collection[str], jobs: Collection[str] = ()
) -> set[int]:
    """The check suites of a commit's CI run (sy-ci-adapter-sharded-jobs): those that ran a
    wanted check; when none has run yet (a gating `test` starts last), those that ran a job of
    the base's CI run (`jobs`: `checks`, `select tests`), so a shard (`pytest (k/n)`) of the same
    run counts and another workflow's job does not."""
    held = {run.suite for run in runs if run.name in wanted}
    return held or {run.suite for run in runs if run.name in jobs}


#: A job that is one shard of a test run (`pytest (2/4)`): which shard a test ran in is not
#: where it ran, so its tests are compared by id alone.
SHARD = re.compile(r"\(\s*\d+\s*/\s*\d+\s*\)\s*$")
#: A job that is one variant of a matrix (`api-tests (node 24)`): its variant is an environment,
#: so a test failing there is that variant's failure.
VARIANT = re.compile(r"\([^()]*\)\s*$")


def test_id(test: Mapping[str, Any]) -> str:
    """One failed test's id as red-on-base compares it (sy-ci-adapter-sharded-jobs): its id,
    whatever job it failed in (`pytest (2/4)` on a pull request, `full suite` on the base),
    except a test failing in a matrix variant's job (`api-tests (node 24)`), which is that job's
    (sy-ci-read-jobs-behind-aggregate-check): the same test failing in another variant is
    another failure. Empty when it names no test."""
    if not test.get("test"):
        return ""
    job = str(test.get("job") or "")
    if job and VARIANT.search(job) and not SHARD.search(job):
        return json.dumps([job, str(test["test"])])
    return str(test["test"])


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


def ci_section(said: Mapping[str, Any]) -> dict[str, Any]:
    """The fix brief's CI section from what `head_ci` read (sy-fix-brief-carries-ci-failures),
    made after the launcher masked that read whole (`Launcher._ci_read`), so no cap here cuts a
    credential below what the mask knows: the failed test ids, each with its job (pytest's
    FAILED and ERROR lines, every job, shards included), the jobs that failed, timed out or were
    cancelled, and why any job's log was not read in full (`unread`). Every list and text is
    capped (`CI_TESTS`, `CI_JOBS`, `CI_TEXT`); what a list left out, at this cap or at the
    read's, is counted in `more`."""
    head = said.get("head")
    if head is None:
        return {"head": None, "said": "the work branch is not on GitHub"}
    jobs = said.get("jobs")
    if jobs is None:
        return {"head": str(head), "said": NO_FINISHED_RUN + str(head)}
    tests: list[dict[str, str]] = []
    omitted = 0
    for job in jobs:
        omitted += int(job.get("left_out") or 0)
        for test in job.get("failed_tests") or ():
            entry = {"test": str(test)[:CI_TEXT], "job": str(job["name"])[:CI_TEXT]}
            if test and entry not in tests:
                tests.append(entry)

    def named(conclusions: Sequence[str] | None) -> list[str]:
        return [
            str(job["name"])[:CI_TEXT]
            for job in jobs
            if (
                job.get("conclusion") in conclusions
                if conclusions
                else job.get("conclusion") not in ("success", "skipped", "neutral")
            )
        ]

    made: dict[str, Any] = {
        "head": str(head),
        "failed_tests": tests,
        "failed_jobs": named(None),
        "timed_out": named(("timed_out",)),
        "cancelled": named(("cancelled",)),
    }
    if said.get("unread"):
        made["unread"] = [str(why)[:CI_TEXT] for why in said["unread"]]
    more: dict[str, str] = {}
    for key, value in list(made.items()):
        keep = CI_TESTS if key == "failed_tests" else CI_JOBS
        over = (omitted if key == "failed_tests" else 0) + max(len(value) - keep, 0)
        if isinstance(value, list) and over:
            more[key] = f"{over} more, not listed"
            made[key] = value[:keep]
    return {**made, **({"more": more} if more else {})}


def flake_evidence(
    port: GitHub,
    flakes: Flakes | None,
    call: Payload,
    token: Token,
    target: Target,
    pull: Pull,
    names: list[str],
    ran: Mapping[str, Check],
    every: Sequence[Check],
) -> tuple[
    dict[str, Any] | None,
    tuple[list[tuple[str, str, str, int | None]], dict[str, Check], set[str]] | None,
]:
    """Whether a red head's failed checks `names` fail only on registered tests, the one read
    every path that lets a flaky test's failure pass goes through (the checking look, the
    checking limit's probe, the merge look, `head_green`; sy-flake-two-strikes-v2). The red
    read (pinned to the very runs chosen here, `ids`) and, when it is flake evidence, each
    failed test (`_flake_failures`: by its exact id, no read job failed at more than one step),
    the failed jobs of those runs' workflow runs by name, and the failed tests. Evidence only
    when the read names every failed test of every failed check, every failed job of those
    workflow runs is a failed check or the very job run a failed test was read from, and every
    failed test is registered."""
    if flakes is None:
        return None, None
    runs = [ran[n] for n in names if n in ran]
    if not runs or len(runs) != len(names) or any(not run.id for run in runs):
        return None, None
    read = getattr(port, "failed_output", None)
    if read is None:
        return None, None
    ids = {run.name: run.id for run in runs}
    said = read(token, target.repository, pull.head, names, call, ids=ids)
    red = {"finding": CHECKS_FAILED + ", ".join(names), "failed": names, "output": said}
    failed = _flake_failures(said, names)
    if failed is None or not every_test(said, names):
        return red, None
    suites = {run.suite for run in runs if run.suite}
    latest = {run.name: run for run in sorted(every, key=lambda run: run.at)}
    jobs = {
        name: run
        for name, run in latest.items()
        if run.failed and (name in names or (run.suite and run.suite in suites))
    }
    named_jobs = {job for _, job, _, _ in failed if job}
    if any(name not in names and name not in named_jobs for name in jobs):
        return red, None  # a failed job naming no test (lint, build): not a flake
    for _, job, _, job_id in failed:
        if job and (job not in jobs or str(jobs[job].id) != str(job_id)):
            return red, None  # read from another run of the job than the failed one: not pinned
    tests = {test for _, _, test, _ in failed}
    tenant, item = str(call["tenant"]), str(call["item"])
    if tests - flakes.registered(tenant, item, target.repository, tests):
        return red, None  # an unregistered failure: red as before
    return red, (failed, jobs, tests)


def quarantined_only(
    port: GitHub,
    flakes: Flakes | None,
    call: Payload,
    token: Token,
    target: Target,
    pull: Pull,
    names: list[str],
    ran: Mapping[str, Check],
    every: Sequence[Check],
) -> bool:
    """Whether every failed check `names` fails only on quarantined tests (`flake_evidence`),
    so its failure no longer counts: nothing is struck or re-run. A read that fails is not."""
    try:
        _, evidence = flake_evidence(port, flakes, call, token, target, pull, names, ran, every)
        if evidence is None or flakes is None:
            return False
        tests = evidence[2]
        return tests <= flakes.quarantined(
            str(call["tenant"]), str(call["item"]), target.repository, tests
        )
    except Exception:
        return False


class CiAdapter(_Adapter):
    """The `ci-adapter` owner of `checking`. It writes only to update a red head's branch.

    A red head whose failed checks' output cannot be read is not red when the stay takes
    `output-unavailable` (its detail's `outcomes`, from a table that has it): the look waits and
    the next look reads it again; unread on `UNREAD_LOOKS` looks of the head (counted in the
    stay's detail by `count`), the outcome is output-unavailable, a fault of the pipeline, not
    the change, so no fix is sent. A stay whose table does not take it is answered red as before.

    At a checking limit (the call's cause is `limit`) it reads the CI provider's status first.
    Down: the observation is dependency-unavailable. Not read: nothing is observed, so the limit
    does what it does without this read, except a branch with no pull request, which is
    reported (`NO_PULL`) for `PushAdapter.look` to open one or end the stay. Operational: the
    head is read as usual, and a head with no check run at all is red (output-unavailable on a
    stay that takes it: there is no output for a fix). A red head first seen unread at the limit
    is read once more there, the limit being the stay's last look.

    A head whose failed checks' latest runs were all cancelled is not red: no fix is sent. Each
    cancelled run is re-run once (`rerun_job`, on a token with actions: write), a head (all its
    checks together) at most `RERUNS_PER_HEAD` times, and the look waits (`cancelled: re-run
    requested`). Each re-run is claimed on the re-run ledger (`reruns`) before it is asked, so
    neither looks at once, nor a look after a lost answer, nor a retried stay, nor a restart asks
    again; the stay's detail shows the claims (`RERUNS`). That is the one write that restarts CI.

    A failed run is re-run the same way, on the same ledger and limits, only when GitHub's
    evidence (`hiccup`, read on a token with actions and contents read) proves it failed only at
    GitHub infrastructure steps (sy-hiccups-infra-steps): the look waits (`infrastructure:
    re-run requested`) and no fix is sent. Any other failed run is never re-run, and a head with
    a check that failed otherwise, or whose evidence cannot be read, is red on it.

    A failed run is re-run the same way, too, when every failed test of every failed check is
    registered in the flake registry (`flakes`, by exact test id for the item's project and
    repository; sy-flake-two-strikes-v2): each such test takes a strike, at its second strike it
    is quarantined and one fix ticket is filed and linked on its registry row, and the look waits
    (`flaky: ...`). A failure of any unregistered test is red as before.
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
        flakes: Flakes | None = None,
    ) -> None:
        super().__init__(port, target_of, outage)
        self._count, self._durations = count, durations
        self._reruns: Reruns = MemoryReruns() if reruns is None else reruns
        self._flakes = flakes
        # The workflow each check suite ran (`_workflows`), by repository and suite: a suite is
        # one workflow run, whose workflow never changes (the last `SUITES` read).
        self._suites: dict[tuple[str, int], str] = {}

    def head_green(self, tenant: str, item: str, head: str) -> dict[str, Any] | None:
        """The green record of `head` when it is the item's pull request's head and its required
        checks (the lane's named checks, else the base's required ones) have all passed on it:
        the pull request's number, the head and the passed checks' names, as a green check's
        outcome carries them (what a person-owned merge is matched against). Read only, no
        write and no re-run (sy-no-change-green-to-review). Anything else (red, pending,
        cancelled, a pull request moved, merged or closed, no check named) is None."""
        target = self._target_of(tenant, item)
        token = self._port.token(target.repository, HEAD_READS)
        pull = self._port.find_pull(token, target.repository, target.branch_of(item))
        if pull is None or not pull.open or pull.merged or pull.head != head:
            return None
        if pull.base != target.base:
            return None
        ran: dict[str, Check] = {}
        every: list[Check] = []
        wanted: list[str] = []
        state, names, named = self._checks(
            token, target, pull, ran, cancelled=True, every=every, wanted_out=wanted
        )
        call = {"tenant": tenant, "item": item, "begun": time.monotonic()}
        if state == "red" and quarantined_only(
            self._port, self._flakes, call, token, target, pull, names, ran, every
        ):
            # Failing on quarantined tests only: those checks count as passed.
            others = [name for name in wanted if name not in names]
            if all(name in ran and ran[name].done and not ran[name].failed for name in others):
                state, names = "green", wanted
                # Green by quarantine only once no fix ticket is owed: the scan is taken last.
                if self._file_flake_tickets(call, target)[1]:
                    return None
        if state != "green" or not names:
            return None
        return {"pull": pull.number, "head": pull.head, **named, "checks": names}

    def head_failures(self, tenant: str, item: str) -> dict[str, Any]:
        """What CI said on the item's work branch head, for its fix brief (`ci_section` makes
        the section of it once masked), read once from GitHub as the App (`head_ci`, within its
        own time), never kept: the fixer has no GitHub access and needs none
        (sy-fix-brief-carries-ci-failures). The lane's CI is the suite of its named checks, else
        of the base's required ones. Raises when the port reads no CI or the branch or its
        checks cannot be read."""
        target = self._target_of(tenant, item)
        read = getattr(self._port, "head_ci", None)
        if read is None:
            raise GitHubError(0, "GET", "head_ci", "this GitHub port reads no CI")
        said: dict[str, Any] = read(
            target.repository, target.branch_of(item), target.checks, target.base
        )
        return said

    def observe(self, call: Payload) -> Observation:
        if call.get("cause") != LIMIT_STATUS:
            return super().observe(call)
        down = self._outage()
        if down is None:
            # Unread, the limit does what it does without the status; but a pushed head with no
            # pull request is still found, so `PushAdapter.look` opens one or ends the stay
            # naming it, never a wait on a status page (sy-branch-reuse-after-merge).
            target = self._target_of(call["tenant"], call["item"])
            token = self._port.token(target.repository, HEAD_READS)
            branch = target.branch_of(call["item"])
            if self._port.find_pull(token, target.repository, branch) is None:
                return self._stuck(f"no pull request for branch {branch}", **{NO_PULL: branch})
            return _waiting("the CI provider's status was not read")
        if down:
            return Observation("dependency-unavailable", {"need": DEPENDENCY})
        return super().observe({**call, "runless": True})

    def _look(
        self, call: Payload, target: Target, token: Token, pull: Pull, seen: dict[str, Any]
    ) -> Observation:
        found = self._checked(call, target, token, pull, seen)
        if found.outcome != "red":
            return found
        # Every red (a failed check, a conflict, no run) names the heads its head is with only
        # merges of the base on top: the one place every red path goes through.
        return Observation("red", {**found.detail, **self._merged_from(token, target, pull)})

    def _checked(
        self, call: Payload, target: Target, token: Token, pull: Pull, seen: dict[str, Any]
    ) -> Observation:
        if pull.merged:
            return _waiting("pull request is already merged", **seen)
        ran: dict[str, Check] = {}
        every: list[Check] = []
        wanted_all: list[str] = []
        state, names, named = self._checks(
            token, target, pull, ran, cancelled=True, every=every, wanted_out=wanted_all
        )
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
        if state == "red":
            proven = self._hiccups(call, target, pull, [ran[n] for n in names if n in ran])
            if proven is not None:
                # Every check that failed otherwise than cancelled failed only at GitHub
                # infrastructure steps, on GitHub's evidence: not a result of the change either.
                runs = [run for run in ran.values() if run.failed]
                return self._rerun(call, stay, target, pull, runs, seen, named, proven)
            flaky, red = self._flaky(
                call, stay, token, target, pull, names, ran, seen, named, every, wanted_all
            )
            if flaky is not None:
                return flaky
        if state == "red" and isinstance(offered, list) and RED_ON_BASE in offered:
            # Compared with the base before the branch is brought up to date (sy-red-on-base,
            # C3): red on the base too, no update starts a new check while the base is red;
            # the item waits on the base going green and is brought up to date after.
            red = red or self._red(call, token, target, pull, names)
            wanted = set(ran) | set(names) if named[CHECKS_CONFIGURED] else None
            if wanted is None:
                # No checks configured, on a port that cannot tell workflows apart (none has
                # `workflow_of`): the base's run that ran a job of the head's failed CI runs.
                suites = {ran[n].suite for n in names if n in ran}
                wanted = {run.name for run in every if run.suite in suites}
            on_base = self._on_base(call, token, target, names, red["output"], wanted, ran)
            if on_base is not None:  # no fix: the item waits on the base going green
                return Observation(RED_ON_BASE, {**seen, **named, **red, **on_base})
        if state == "red" and not call.get("runless"):
            if self._updated(token, target.repository, pull):
                return _waiting("red: branch updated from its base", failed=names, **named, **seen)
            # GitHub refused the update (422): nothing to update, a conflict, or a head that
            # moved. The pull request read before is not evidence of which (its mergeable may be
            # stale, or not computed yet), so it is read again now.
            again = self._port.find_pull(token, target.repository, target.branch_of(call["item"]))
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
            # In progress: started and not ended. A queued run has not started executing. Any
            # job of the head's CI run counts, not only the wanted checks: a gating check
            # (`test`) starts only once the jobs it needs (the `pytest (k/n)` shards) have
            # ended, so while they run it has not started (sy-ci-adapter-sharded-jobs).
            running: list[str] = []
            if call.get("runless") and call.get("running"):
                running = self._running(token, target, every, names, named[CHECKS_CONFIGURED])
            if running:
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
        # The ticket scan is taken last, after GitHub is read: a strike recorded by a look at
        # once (whose filing failed) is seen here, so no look reads green on an older scan.
        if self._file_flake_tickets(call, target)[1]:
            return _waiting(OWED, **seen)
        return Observation("green", {**seen, **named, "checks": names})

    def _merged_from(self, token: Token, target: Target, pull: Pull) -> dict[str, Any]:
        """A red head's `BASE_MERGED_FROM`: the heads it is with only merges of the base on top
        (a branch update made it), for the progress guard to count it as them
        (sy-unrelated-failure-base-merge-progress). Nothing when it is no such merge, or when
        its commits cannot be read (the head is then judged as itself, as before); when a deeper
        read fails, the heads read before it."""
        below: list[str] = []
        try:
            for sha in base_merges(self._port, token, target.repository, pull.base, pull.head):
                below.append(sha)
        except GitHubError:
            pass  # a deeper read failed: what GitHub showed before it still holds
        return {BASE_MERGED_FROM: below} if below else {}

    def _running(
        self, token: Token, target: Target, every: list[Check], wanted: list[str], named: bool
    ) -> list[str]:
        """The jobs of the head's CI run in progress (sy-ci-adapter-sharded-jobs), of its runs
        `every`: the run that ran a wanted check, or, before any has started, the one that ran a
        job of the base's CI run (`ci_suites`); another workflow's job does not count. With no
        wanted checks named (`named` false), every check run of the head is wanted."""
        runs = every
        scoped = self._ci_runs(token, target, every, wanted) if named else None
        if scoped is not None:
            runs = scoped
        elif named:  # a port that cannot tell workflows apart: by the jobs' names, as before
            suites = ci_suites(every, wanted)
            if not suites and (base := base_head(self._port, token, target)) is not None:
                theirs = self._port.checks(token, target.repository, base)
                ci = ci_suites(theirs, wanted)
                suites = ci_suites(every, wanted, {run.name for run in theirs if run.suite in ci})
            runs = [run for run in every if run.suite in suites]
        latest = {run.name: run for run in sorted(runs, key=lambda run: run.at)}
        return sorted(n for n, run in latest.items() if run.status == "in_progress")

    def _workflows(self, target: Target, runs: Iterable[Check]) -> dict[int, str]:
        """The workflow each check suite of `runs` ran (the port's `workflow_of`, one job read
        per suite, on a token that reads Actions), by suite: only those known. A run with no
        suite or id, one that is no Actions job (another App's check), and a read GitHub refused
        or failed leave its suite out."""
        found: dict[int, str] = {}
        todo: dict[int, int] = {}
        for run in runs:
            if run.suite in found or run.suite in todo or not run.suite or not run.id:
                continue
            if (known := self._suites.get((target.repository, run.suite))) is not None:
                found[run.suite] = known
            else:
                todo[run.suite] = run.id
        if not todo:
            return found
        read = self._port.workflow_of  # type: ignore[attr-defined]
        try:
            token = self._port.token(target.repository, {"actions": "read"})
        except (GitHubError, KeyError, TypeError, ValueError, OSError):
            return found
        for suite, job in todo.items():
            try:
                name = read(token, target.repository, job)
            except (GitHubError, KeyError, TypeError, ValueError, OSError):
                continue
            if isinstance(name, str) and name:
                found[suite] = self._suites[(target.repository, suite)] = name
                while len(self._suites) > SUITES:
                    self._suites.pop(next(iter(self._suites)))
        return found

    def _ci_runs(
        self, token: Token, target: Target, every: list[Check], wanted: list[str]
    ) -> list[Check] | None:
        """The runs of `every` (a head's) in the head's CI workflow, by workflow identity
        (`_workflows`), never by a job's name another workflow may share: the workflow that ran
        a wanted check on the head, or, before any has started there (a gating `test` starts
        last), the one that ran a wanted check on the base. None when the port cannot tell
        workflows apart; empty when no CI workflow is known by its identity (no wanted check ran,
        or GitHub did not say what workflow it ran) (sy-ci-adapter-sharded-jobs)."""
        if not hasattr(self._port, "workflow_of"):
            return None
        held = [run for run in every if run.name in wanted]
        if not held and (base := base_head(self._port, token, target)) is not None:
            held = [
                r for r in self._port.checks(token, target.repository, base) if r.name in wanted
            ]
        # Only a workflow known by its identity is the CI workflow: a read GitHub refused or
        # failed is never made up by matching jobs by name, which another workflow may share.
        # A wanted check of the head is the head's CI by its own name (as GitHub requires it);
        # any other job is only in a CI workflow known by its identity.
        own = [run for run in every if run.name in wanted]
        theirs = self._workflows(target, held)
        ci = {theirs[run.suite] for run in held if run.suite in theirs}
        if not ci:
            return own  # no CI workflow known: no other job of the head is proven its
        mine = self._workflows(target, every)  # a suite not known is not the CI workflow's
        return [run for run in every if run.name in wanted or mine.get(run.suite) in ci]

    def _on_base(
        self,
        call: Payload,
        token: Token,
        target: Target,
        names: list[str],
        output: Any,
        wanted: Collection[str] | None = None,
        ran: Mapping[str, Check] | None = None,
    ) -> dict[str, Any] | None:
        """The wait on the base when every test the head failed failed on the base branch's
        head too (sy-red-on-base): both reads are readable, each check the head failed names its
        failed tests, and every one of them failed on the base as well, compared by test id,
        not by the check or job it failed in (sy-ci-adapter-sharded-jobs: a pull request's
        `pytest (k/n)` shard against the base's `full suite`), so a head failing a test of its
        own (or a compiler error with no test named) is not held. The wait names the base's
        checks that failed those tests. None when the base is not red on them (or its head
        cannot be read)."""
        base = base_head(self._port, token, target)
        if base is None:
            return None
        runs = self._port.checks(token, target.repository, base)
        # Each check the head failed is compared with the base's run of the same workflow, by
        # its identity (`_workflows`), never by a job name another workflow may share: another
        # workflow failing the same test there is no evidence about this one's.
        flows: dict[str, str] | None = None  # the head's failed checks' workflows, by check
        based: dict[str, str] = {}  # the base's checks' workflows, by check
        on_base: dict[int, str] = {}
        if ran is not None and hasattr(self._port, "workflow_of"):
            heads = [ran[name] for name in names if name in ran]
            on_head = self._workflows(target, heads)
            if len(heads) != len(names) or any(run.suite not in on_head for run in heads):
                return None  # what workflow failed is not known: no evidence of the same one
            flows = {name: on_head[ran[name].suite] for name in names}
            # The base's runs' workflows; one not known is not the same workflow.
            on_base = self._workflows(target, runs)
            runs = tuple(run for run in runs if on_base.get(run.suite) in flows.values())
        elif wanted is not None:
            # A port that cannot tell workflows apart: the base's run that ran a wanted check.
            suites = ci_suites(runs, wanted)
            runs = tuple(run for run in runs if run.suite in suites)
        latest = {run.name: run for run in sorted(runs, key=lambda run: run.at)}
        if flows is not None:  # each of the base's checks compared: its run's workflow
            based = {name: on_base[run.suite] for name, run in latest.items()}
        # The base's failed checks, whatever their names: a pull request's tests run in shards
        # (`pytest (k/n)`) where the base runs them in one job (`full suite`), so the same test
        # fails under another job's name there (sy-ci-adapter-sharded-jobs).
        failing = sorted(n for n, run in latest.items() if run.failed)
        if not names or not failing:
            return None
        read = getattr(self._port, "failed_output", None)
        # The log read is of the very runs chosen here (`ids`), not of a newer run of the same
        # name another workflow made on the base.
        pinned = {"ids": {name: latest[name].id for name in failing}} if flows else {}
        said = read(token, target.repository, base, failing, call, **pinned) if read else None
        if not readable(output) or not readable(said):
            return None  # an unread head is the output-unavailable path's, not this one's
        ours, theirs = test_ids(output, names), test_ids(said, failing)
        if not all(ours.get(name) for name in names) or not every_test(output, names):
            # The same check's name is no evidence of the same failure: each check the head
            # failed must name its failed tests, every one of them. A list cut at its cap, or
            # missing a shard whose log GitHub did not give, may leave out a test of its own.
            return None
        # Compared by test id, not by the job or check it failed in: every test the head failed
        # must have failed on the base as well.
        mine = set().union(*(ours[name] for name in names))
        if flows is not None:
            # Workflow by workflow: what a head's check failed failed in the base's same one.
            for name in names:
                same = [t for n, t in theirs.items() if based.get(n) == flows[name]]
                if not ours[name] <= set().union(*same):
                    return None
        elif not mine <= set().union(*theirs.values()):
            return None
        # The wait is on the base's checks that failed those tests, not on any other red there.
        failing = sorted(n for n in failing if theirs.get(n, set()) & mine)
        why = (
            f"the checks {', '.join(names)} failed on the base {target.base} at {base} on the "
            "same tests: "
            "not this change's failure; no fix is sent, the item waits for the base to go "
            "green, then is brought up to date and checked again"
        )
        return {
            "need": BASE_GREEN,
            "repository": target.repository,
            "base": target.base,
            "base_head": base,
            "base_failed": failing,
            BASE_LOG: logged(said),  # under `output`: withheld by every release
            "reason": why,
        }

    def _hiccups(
        self, call: Payload, target: Target, pull: Pull, runs: list[Check]
    ) -> dict[str, str] | None:
        """What proves each of `runs` (the head's checks that failed otherwise than cancelled)
        failed only at GitHub infrastructure steps (`hiccup`), by check; None unless every one
        is proven. The port's optional `attempt(repository, job, call)` reads it, within its
        own bound of the look (`CheckOutput.attempt`: no retry, so the red look after it keeps
        its time), or gives none. Evidence that cannot be read (a port without `attempt`, no
        token that reads Actions and contents, any read GitHub fails or is too slow for) proves
        nothing, and the first check not proven ends the reads: the head is red as before."""
        read = getattr(self._port, "attempt", None)
        if read is None or not runs or not all(run.id for run in runs):
            return None
        proven: dict[str, str] = {}
        for run in runs:
            try:
                attempt = read(target.repository, int(run.id), call)
            except (GitHubError, ValueError, TypeError, KeyError, OSError):
                return None
            if not isinstance(attempt, Attempt):
                return None
            ok, why = hiccup(attempt, pull.head, run.name, int(run.id))
            if not ok:
                return None
            proven[run.name] = why
        return proven

    def _file_flake_tickets(self, call: Payload, target: Target) -> tuple[dict[str, str], bool]:
        """Every look files the fix ticket of each quarantined test with none (a filing that
        failed before is retried here, on the next pass, whatever the head's checks say). The
        tickets filed now, and whether one is still owed (a filing failed): a look owing one
        never reads green, so the item stays in checking, and its observer's ordinary pass
        retries the filing, until the ticket is filed (or the stay's limit puts it to a
        person); finding flake-ticket-retry-missing."""
        if self._flakes is None:
            return {}, False
        try:
            filed = self._flakes.file_tickets(
                str(call["tenant"]), str(call["item"]), target.repository
            )
        except Exception:
            return {}, True  # retried on the next look
        return filed, False

    def _flaky(
        self,
        call: Payload,
        stay: Mapping[str, Any],
        token: Token,
        target: Target,
        pull: Pull,
        names: list[str],
        ran: dict[str, Check],
        seen: dict[str, Any],
        named: dict[str, bool],
        every: list[Check],
        wanted: list[str],
    ) -> tuple[Observation | None, dict[str, Any] | None]:
        """A red head whose failed checks fail only on registered flaky tests
        (sy-flake-two-strikes-v2). None (red as before, a person's when it is no progress)
        unless the read is flake evidence (`flake_evidence`). Then: a test quarantined before
        counts as passed; each other takes a strike once per failed job run it failed in (a run
        struck before strikes nothing again), and at its second strike is quarantined (one fix
        ticket filed after that commit); if every failed test is now quarantined the failed
        checks count as passed (green once the other wanted checks are, and no ticket is
        owed), else the failed jobs (the upstream shards behind an aggregate check, which
        GitHub re-runs with it) are re-run once on the re-run ledger and the look waits; a head
        whose re-runs cannot cover them is red. At the checking limit (`runless`) the strikes
        are recorded but nothing is re-run: a head whose failed tests are all quarantined then
        counts as passed, any other is red.
        Second: the red read made here."""
        tenant, item, repository = str(call["tenant"]), str(call["item"]), target.repository
        try:
            red, evidence = flake_evidence(
                self._port, self._flakes, call, token, target, pull, names, ran, every
            )
        except Exception:
            return None, None
        if evidence is None or self._flakes is None:
            return None, red
        failed, jobs, tests = evidence
        try:
            before = self._flakes.quarantined(tenant, item, repository, tests)
            rows: dict[str, dict[str, Any]] = {}
            targets: list[Check] = []
            # Each test's strike key: the failed job runs it failed in (its own job's run id,
            # else the check's); the registry strikes once per run, so one job run's failure
            # is one strike however the others change. Struck at the checking limit's look too
            # (where nothing is re-run), so a second failure seen first there is recorded and
            # quarantines its test rather than sending the item to a fix (finding
            # quarantine-does-not-unblock).
            keys: dict[str, set[str]] = {}
            for check, job, test, job_id in failed:
                if test in before:
                    continue
                keys.setdefault(test, set()).add(str(job_id if job else ran[check].id))
            if not call.get("runless"):
                upstream = [run for name, run in jobs.items() if name not in names]
                held = {run.suite for run in upstream if run.suite}
                targets = upstream + [
                    run for run in ran.values() if run.name in names and run.suite not in held
                ]
            by_key: dict[str, set[str]] = {}
            for test, of in keys.items():
                by_key.setdefault(",".join(sorted(of)), set()).add(test)
            for key, struck in sorted(by_key.items()):
                rows.update(self._flakes.strike(tenant, item, repository, struck, key))
            if set(rows) != set(keys):
                return None, red
        except Exception:
            return None, red
        try:
            now = self._flakes.quarantined(tenant, item, repository, tests)
        except Exception:
            return None, red
        # The ticket scan is taken after the quarantine is read (and after the strike's
        # commit): a row another look quarantined at once, whose filing failed, is in `now`
        # only if it is committed, and then this scan sees it owed (finding
        # flake-ticket-retry-missing).
        filed, owed = self._file_flake_tickets(call, target)
        flaky = {
            test: {
                **rows.get(test, {}),
                "quarantined": test in now,
                "ticket": rows.get(test, {}).get("ticket") or filed.get(test),
            }
            for test in sorted(tests)
        }
        if tests <= now:
            # Every failed test is quarantined: its failure no longer counts, and the item
            # goes on (green once the other wanted checks have passed).
            others = [name for name in wanted if name not in names]
            if any(name not in ran or not ran[name].done or ran[name].failed for name in others):
                why = "flaky: quarantined tests only (" + ", ".join(sorted(tests)) + ")"
                return _waiting(why + "; checks pending", **seen, **{FLAKY: flaky}), red
            if owed:
                return _waiting(OWED, **seen, **{FLAKY: flaky}), red
            return Observation("green", {**seen, **named, "checks": wanted, FLAKY: flaky}), red
        if call.get("runless"):
            return None, red  # at the limit nothing is re-run: red (its strikes are recorded)
        kept = self._reruns.kept(repository, pull.head)
        fresh = [run for run in targets if run.id not in kept]
        if fresh and len(kept) + len(fresh) > RERUNS_PER_HEAD:
            return None, red  # the head's re-runs cannot cover it (its strikes are recorded)
        waited = self._rerun(call, stay, target, pull, targets, seen, named)
        why = "flaky: registered flaky tests only (" + ", ".join(sorted(tests)) + "); "
        why += str(waited.detail.get("waiting", "")).removeprefix("cancelled: ")
        return Observation(None, {**waited.detail, "waiting": why, FLAKY: flaky}), red

    def _rerun(
        self,
        call: Payload,
        stay: Mapping[str, Any],
        target: Target,
        pull: Pull,
        runs: list[Check],
        seen: dict[str, Any],
        named: dict[str, bool],
        infrastructure: Mapping[str, str] | None = None,
    ) -> Observation:
        """A head whose failed checks were all cancelled, or (`infrastructure`, what proves it
        by check) failed only at GitHub infrastructure steps beside any cancelled: each such run
        not claimed before is claimed on the re-run ledger and then asked to re-run
        (`rerun_job`), the head at most `RERUNS_PER_HEAD` times, and the look waits. A run
        claimed before (asked, refused, or sent with no answer read: GitHub may have taken it),
        or one on a head with its re-runs spent, is not asked: the look waits, and the stay's
        limit and default do what they do. Nothing here raises on GitHub's refusal."""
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
        kind = f"{INFRA}: " if infrastructure else "cancelled: "
        why = kind + "; ".join(dict.fromkeys(said))
        more: dict[str, Any] = {INFRA: dict(infrastructure)} if infrastructure else {}
        return _waiting(
            why,
            **seen,
            **named,
            **more,
            cancelled=[run.name for run in runs if run.cancelled],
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
        saved: Callable[[Payload], Mapping[str, Any] | None] | None = None,
        queue_of: Callable[[str, str, str], Mapping[str, Any] | None] | None = None,
        keep_queue: Callable[..., None] | None = None,
        flakes: Flakes | None = None,
    ) -> None:
        super().__init__(port, target_of)
        self._method, self._count = method, count
        # The flake registry (sy-flake-two-strikes-v2): a head failing on quarantined tests
        # only is not red here either, as in checking; and no head merges while a quarantined
        # test's fix ticket is owed (each look files it).
        self._flakes = flakes
        # The queue state the store keeps of a head of an item (Items.queue_head and
        # keep_queue: enqueued, the removals seen then, an operator's removal, an ejection
        # answered), read and written by tenant, item and head, whatever stay or dispatch the
        # call is (sy-merge-queue-retry-reenqueue): a retry of the merge in a new dispatch sees
        # a head an earlier dispatch's look enqueued, and never enqueues it again once it left
        # the queue unmerged. None: only the stay's own saved detail is read, as before.
        self._queue_of, self._keep_queue = queue_of, keep_queue
        # The open stay's saved detail, as the store keeps it (what `count` wrote: the queue
        # state the observer's looks saved), or None when the item has left that stay. The
        # merging limit's probe is the workflow's call, which carries none of it: it reads
        # this (sy-merge-queue-v3), so a head an operator removed is never enqueued again.
        self._saved = saved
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

    def _quarantined(self, takes: Any, failing: list[str], why: str, **seen: Any) -> Observation:
        """A merge GitHub will not make of a head whose checks `failing` count as passed only
        because they fail on quarantined tests (sy-flake-two-strikes-v2; finding
        quarantine-does-not-unblock): GitHub still reads them red, and no fix of the item
        changes that (the test's fix is its ticket's). A person's: `no-progress` on a table
        whose merging takes it, else the stay waits (and its limit puts it to a person); never
        `conflict`, which sends the item to a fix."""
        why = (
            f"{why}; checks {', '.join(failing)} fail only on quarantined flaky tests, which"
            " GitHub still counts: no fix of the item changes that"
        )
        if isinstance(takes, list) and NO_PROGRESS in takes:
            return Observation(NO_PROGRESS, {**seen, "finding": why, "reason": why})
        return _waiting(why, **seen)

    def _unmergeable(
        self,
        call: Payload,
        stay: Mapping[str, Any],
        pull: Pull,
        seen: dict[str, Any],
        stuck: Callable[..., Observation] | None = None,
    ) -> Observation:
        """Green checks, and GitHub calls the pull request `blocked`: looked at again,
        since GitHub may not have recomputed it since the last check completed; only
        UNMERGEABLE_LOOKS looks on one head are a finding (`stuck`: `conflict`, or a
        person's when the checks are green by quarantine only)."""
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
        return (stuck or self._stuck)(f"GitHub will not merge: {said}", **seen)

    def _reviewed(self, token: Token, repository: str, pull: Pull, reviewed: Any) -> bool:
        """Whether the head is the reviewed commit, or the reviewed commit with only merges of
        the base branch on top: a moved base does not ask for another review (3.6). Only a stay
        of a table before level 9 (no `approved_head`, no outcomes) is looked at this way."""
        if pull.head == reviewed or not isinstance(reviewed, str):
            return bool(pull.head == reviewed)
        return reviewed in list(
            base_merges(self._port, token, repository, pull.base, pull.head, until=reviewed)
        )

    def _queue(self, token: Token, repository: str, pull: Pull) -> Queue | None:
        """The merge queue the pull request's base requires, or None: none required, or a port
        that cannot use one (it merges directly, as before the queue)."""
        read = getattr(self._port, "merge_queue", None)
        if read is None:
            return None
        queue: Queue = read(token, repository, pull.number)
        return queue if queue.enabled else None

    def observe(self, call: Payload) -> Observation:
        """A look, as every owner's; asked at the merging limit (`LIMIT_STATUS`, a table whose
        merging takes `no-progress`), a pull request GitHub's merge queue holds is `running`:
        the stay goes on, a limit at a time, until GitHub merges or ejects it.

        Every call reads the queue state the store saved for its stay (sy-merge-queue-v3): a
        call delivered again after its first reply was lost, or the limit's probe, sees the head
        it enqueued, and never enqueues it again after an operator removed it. The workflow's own
        call of a marked stay whose head is enqueued (delivered again too) is answered
        QUEUED_OUTCOME, so the workflow asks the queue at its limit instead of retrying the
        merge; an observer's look (the stored stay, with `entered_at`) waits, as before."""
        kept = self._saved(call) if self._saved is not None else None
        if isinstance(kept, Mapping):
            stay = call.get("detail") or {}
            if call.get("cause") == LIMIT_STATUS:
                call = {**call, "detail": {**stay, **kept}}
            else:
                queue_state = {k: kept[k] for k in (QUEUED, QUEUE_SEEN) if k in kept}
                call = {**call, "detail": {**stay, **queue_state}}
        seen = super().observe(call)
        if call.get("cause") == LIMIT_STATUS and seen.outcome is None and QUEUED in seen.detail:
            return Observation(RUNNING, seen.detail)
        stay = call.get("detail") or {}
        # The workflow's own call (an observer's look is an open stay as the store reads it,
        # with its `entered_at`), not its limit's probe.
        owner = "entered_at" not in call and call.get("cause") != LIMIT_STATUS
        if (
            owner
            and seen.outcome is None
            and isinstance(stay, Mapping)
            and stay.get(MERGE_QUEUE) is True
            and _enqueued_here(stay, seen.detail)
        ):
            return Observation(QUEUED_OUTCOME, dict(seen.detail))
        return seen

    def _enqueue(
        self,
        call: Payload,
        target: Target,
        repository: str,
        pull: Pull,
        queue: Queue,
        seen: dict[str, Any],
    ) -> Observation:
        """Add the green, approved head to the merge queue, with a token minted for that call
        that may write the queue (QUEUE_WRITES); the stay waits for GitHub to merge it. The
        head enqueued (`QUEUED`) and how many removals of it GitHub had recorded then
        (`QUEUE_SEEN`) are kept on the stay, so a later look that finds it out of the queue,
        unmerged, reads only the removal that came after."""
        put = getattr(self._port, "enqueue", None)
        if put is None:  # a port that reads a queue and cannot add to it: nothing merges here
            return self._stuck("the base requires a merge queue this port cannot enqueue in")
        if call.get("cause") == LIMIT_STATUS:
            # The limit's probe only reads (sy-merge-queue-v3): it never enqueues, so a head
            # an operator took out of the queue is not put back by a timeout.
            return _waiting(
                "not in the merge queue at the limit; not enqueued by the probe", **seen
            )
        token: Token | None
        try:
            token = self._port.token(
                repository, permissions_for(QUEUE_WRITES, target.workflow_files)
            )
        except GitHubError as error:
            if error.status not in (403, 422):
                raise
            token = None
        # GitHub mints a token with the permissions the installation has, which may be fewer
        # than asked: only a token it says may write the queue enqueues (sy-merge-queue-v3).
        if token is None or token.permissions.get("merge_queues") != "write":
            # The App's installation lacks the grant: nothing is enqueued, and only a person
            # (granting it) can clear that.
            why = (
                f"the GitHub App is not granted {MISSING_GRANT} on {repository}, which its"
                " merge queue needs: not enqueued"
            )
            stay = call.get("detail") or {}
            offered = stay.get("outcomes") if isinstance(stay, Mapping) else None
            if isinstance(offered, list) and NO_PROGRESS in offered:
                return Observation(
                    NO_PROGRESS, {**seen, "finding": why, "reason": why, "missing": MISSING_GRANT}
                )
            # A table whose merging takes no `no-progress` (pinned before the queue): the stay
            # ends by its failure route, its reason (the missing grant) on the decision's
            # question, rather than waiting out a limit whose question would not name it.
            return Observation(
                ENDED, {**seen, "reason": why, "route": "failure", "missing": MISSING_GRANT}
            )
        # Kept by item and head before it is sent (sy-merge-queue-retry-reenqueue): GitHub may
        # take the enqueue, this call's stay close and an operator remove the head before this
        # call's save after it lands; a retry in a new dispatch then reads the head as enqueued
        # (with the removals before), sees the removal, and never sends the enqueue again. An
        # answer that does not say whether GitHub took it (an error raised) leaves it kept: the
        # head is not enqueued again, and its limit takes it to a person.
        self._keep(call, pull.head, "enqueuing", None, len(queue.removed))
        try:
            entry: Queue = put(token, repository, queue.id, pull.head)
        except GitHubError as error:
            if error.status not in (409, 422):
                raise
            # GitHub would not (the head moved, or it is not mergeable yet): looked at again,
            # and enqueued then, the head not kept as enqueued.
            self._keep(call, pull.head, "refused")
            return _waiting(f"the merge queue did not take the head: {error.said}", **seen)
        # A workflow that runs the queue's steps is told this stay's head is enqueued (`observe`
        # answers its owner call QUEUED_OUTCOME): its merging limit then asks whether the queue
        # still holds it (sy-merge-queue-v3).
        held = self._held(call, pull, entry, queue)
        return _waiting("enqueued in the merge queue", **seen, **held)

    def _held(
        self, call: Payload, pull: Pull, entry: Queue, queue: Queue, *, known: bool = False
    ) -> dict[str, Any]:
        """What the stay keeps of a head in the queue: QUEUED (the head, the merge group's
        commit) and, unless the stay `known`s it already, QUEUE_SEEN (the removals before)."""
        self._count(call, QUEUED, pull.head, entry.group or "")
        kept: dict[str, Any] = {QUEUED: {"head": pull.head, "said": entry.group or ""}}
        removals: int | None = None
        if not known:
            removals = len(queue.removed)
            self._count(call, QUEUE_SEEN, pull.head, str(removals))
            kept[QUEUE_SEEN] = {"head": pull.head, "said": str(removals)}
        self._keep(call, pull.head, "queued", entry.group or "", removals)
        return kept

    def _keep(
        self, call: Payload, head: str, kind: str, said: str | None = None, seen: int | None = None
    ) -> None:
        """Keep the queue state of the call's item's `head` in the store, by item and head
        (`keep_queue`), whatever stay or dispatch the call is."""
        tenant, item = call.get("tenant"), call.get("item")
        if self._keep_queue is not None and tenant is not None and item is not None:
            self._keep_queue(str(tenant), str(item), head, kind, said, seen)

    def _operator_removed(
        self, call: Payload, pull: Pull, said: str, takes: bool, seen: dict[str, Any]
    ) -> Observation:
        """The queue let go of the head by no check or conflict (an operator, the queue
        cleared), unmerged: kept for the item and head, so no call of any stay or dispatch
        enqueues it again; no progress, for a person (on a table whose merging takes no
        `no-progress`, the stay waits for its limit, whose default ends at a decision)."""
        self._keep(call, pull.head, "removed", said)
        why = f"removed from the merge queue at head {pull.head}, {said}; not enqueued again"
        if takes:
            return Observation(NO_PROGRESS, {**seen, "finding": why, "reason": why})
        return _waiting(f"{why}; a person decides at the limit", **seen)

    def _removed(
        self,
        call: Payload,
        target: Target,
        token: Token,
        pull: Pull,
        queue: Queue,
        stay: Mapping[str, Any],
        seen: dict[str, Any],
    ) -> Observation:
        """The queue let go of the head this stay enqueued, and GitHub (read in the same call)
        has not merged it. Only a removal GitHub recorded since the enqueue is read: none yet,
        and the stay looks again. A failed merge_group check or a conflict there (`ejection`)
        is answered as a red check's is: back to the checks (`moved`), naming the check that
        failed, with what it said; read from the merge group's commit the stay kept, else the
        one GitHub's removal names. A head the queue has ejected before is no progress, for a
        person: `no-progress`, on a table whose merging takes it; on one whose merging does
        not (a pinned table), the stay waits for its limit, whose default ends at a decision,
        never at a fix. Any other removal (by hand, the queue cleared) is not a red check: it
        is a person's too, the same way, and the head is not enqueued again in this stay."""
        offered = stay.get("outcomes")
        takes = isinstance(offered, list) and NO_PROGRESS in offered
        kept = stay.get(QUEUE_SEEN)
        before = 0
        if isinstance(kept, Mapping) and kept.get("head") == pull.head:
            with suppress(TypeError, ValueError):
                before = max(0, int(str(kept.get("said") or 0)))
        fresh = queue.removed[before:]
        if not fresh:
            if takes and call.get("cause") == LIMIT_STATUS:
                # At the limit, the saved queue state says this head was enqueued, and it is
                # out of the queue, unmerged (sy-merge-queue-v3): no progress, for a person;
                # never enqueued again.
                return self._operator_removed(
                    call, pull, "unmerged, by the merging limit", takes, seen
                )
            return _waiting(
                "out of the merge queue, unmerged: GitHub has not said why yet",
                **seen,
                **{QUEUED: stay[QUEUED]},
            )
        removed_at, said = fresh[-1]
        if not ejection(said):
            told = f"by no check or conflict: {said or 'no reason given'}"
            return self._operator_removed(call, pull, told, takes, seen)
        ejections = len(queue.ejections())
        detail: dict[str, Any] = {**seen, "ejections": max(1, ejections), "said": said}
        finding = f"{QUEUE_EJECTED}{pull.head}"
        # The merge group the removal names comes first: GitHub rebuilds a group when one ahead
        # of it leaves the queue, so the group the stay saved may not be the one that failed.
        # The saved one only when the removal names none, or names the head itself.
        group: Any = removed_at if removed_at != pull.head else None
        if not (isinstance(group, str) and HEAD.fullmatch(group)):
            enqueued = stay.get(QUEUED)
            group = enqueued.get("said") if isinstance(enqueued, Mapping) else None
        if isinstance(group, str) and HEAD.fullmatch(group):
            detail["group"] = group
            names = target.checks
            if names is None:
                names = self._port.required_checks(token, target.repository, pull.base) or None
            runs = self._port.checks(token, target.repository, group)
            latest = {run.name: run for run in sorted(runs, key=lambda run: run.at)}
            wanted = sorted(latest if names is None else set(names))
            failed = [name for name in wanted if name in latest and latest[name].failed]
            if failed:
                read = getattr(self._port, "failed_output", lambda *_: "output unavailable")
                detail.update(
                    {
                        CHECKS_CONFIGURED: names is not None,
                        "failed": failed,
                        "output": read(token, target.repository, group, failed, call),
                    }
                )
                finding += f": {CHECKS_FAILED}{', '.join(failed)}"
        if "failed" not in detail:
            finding += f": {said or 'removed from the queue'}"
        detail["finding"] = finding
        if ejections < 2:
            # Back to its checks. The enqueue is spent only once the item has entered a checking
            # stay after this answer (the store reads it so: `_of_head`): until then every call,
            # a retry in a new dispatch too, answers this ejection again and enqueues nothing.
            self._keep(call, pull.head, "ejected")
            return Observation("moved", detail)
        again = f"no progress: the merge queue ejected head {pull.head} again ({finding})"
        if takes:
            return Observation(NO_PROGRESS, {**detail, "reason": again})
        return _waiting(f"{again}; a person decides at the limit", **detail)

    def _queued(
        self,
        call: Payload,
        target: Target,
        token: Token,
        pull: Pull,
        queue: Queue,
        stay: Mapping[str, Any],
        seen: dict[str, Any],
    ) -> Observation | None:
        """The look at a head whose base requires a merge queue, before its checks are read:
        merged (GitHub may have merged it since the pull request was read), in the queue (the
        stay goes on), out of it since this stay enqueued it (`_removed`), or None: enqueued
        once its checks are green. A head ejected twice already, on a table whose merging
        takes no `no-progress`, is not enqueued again: the stay waits for its limit."""
        if queue.merged:
            return Observation("merged", {**seen, "sha": queue.merge_sha})
        stay = self._of_head(call, stay, pull.head)
        if queue.head is not None and queue.head != pull.head:
            return _waiting("the head moved while the merge queue was read", **seen)
        if queue.entry is not None:  # in the queue: merged when GitHub says so
            held = stay.get(QUEUE_SEEN)
            known = isinstance(held, Mapping) and held.get("head") == pull.head
            return _waiting(
                f"in the merge queue ({queue.entry.lower()})",
                **seen,
                **self._held(call, pull, queue, queue, known=known),
            )
        offered = stay.get("outcomes")
        removed = stay.get(QUEUE_REMOVED)
        if isinstance(removed, Mapping) and removed.get("head") == pull.head:
            # An operator's removal of this head, seen by any earlier call: never enqueued
            # again, whatever GitHub recorded since (sy-merge-queue-retry-reenqueue).
            takes = isinstance(offered, list) and NO_PROGRESS in offered
            return self._operator_removed(call, pull, str(removed.get("said")), takes, seen)
        enqueued = stay.get(QUEUED)
        if isinstance(enqueued, Mapping) and enqueued.get("head") == pull.head:
            return self._removed(call, target, token, pull, queue, stay, seen)
        if len(queue.ejections()) >= 2 and not (
            isinstance(offered, list) and NO_PROGRESS in offered
        ):
            why = f"no progress: the merge queue ejected head {pull.head} twice already"
            return _waiting(f"{why}; a person decides at the limit", **seen)
        return None

    def _of_head(self, call: Payload, stay: Mapping[str, Any], head: str) -> Mapping[str, Any]:
        """The stay's detail with the queue state the store keeps for the item's `head`
        (`queue_of`, by item and head, whatever stay or dispatch kept it) on top: QUEUED and
        QUEUE_SEEN while its enqueue is not spent, QUEUE_REMOVED once an operator's removal was
        seen. An enqueue spent (an ejection answered, and the item has been back to its checks
        since) leaves the head free to be enqueued again."""
        tenant, item = call.get("tenant"), call.get("item")
        if self._queue_of is None or tenant is None or item is None:
            return stay
        kept = self._queue_of(str(tenant), str(item), head)
        if not isinstance(kept, Mapping) or not kept:
            return stay
        merged = dict(stay)
        removed = kept.get("removed")
        if isinstance(removed, str):
            merged[QUEUE_REMOVED] = {"head": head, "said": removed}
        queued, seen = kept.get("queued"), kept.get("seen")
        if kept.get("spent"):
            for key in (QUEUED, QUEUE_SEEN):
                own = merged.get(key)
                if isinstance(own, Mapping) and own.get("head") == head:
                    merged.pop(key)
        elif isinstance(queued, str):
            merged[QUEUED] = {"head": head, "said": queued}
            if isinstance(seen, int):
                merged[QUEUE_SEEN] = {"head": head, "said": str(seen)}
        return merged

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
        # The head the item's workflow recorded for this stay as approved (R9; APPROVED in
        # sortyard.kernel.item): on every stay of a level 9 table (the gate records it; the
        # stay is sent its outcomes), its sole merge authorization. The live head
        # must be it exactly, a base update's merge included. A stay that names none (one
        # recorded before the merge gate, a missing or malformed candidate, None) never merges
        # and never falls back to the stay's head: it goes back to a review, or, on a table
        # whose merging cannot send it there, to a person.
        gated = APPROVED_HEAD in stay or isinstance(takes, list)
        authorized = stay.get(APPROVED_HEAD)
        bound = isinstance(authorized, str) and bool(HEAD.fullmatch(authorized))
        seen = {**seen, "reviewed": reviewed}
        if pull.merged:
            return Observation("merged", {**seen, "sha": pull.merge_sha})
        if not gated:
            # A stay of a table before level 9 (its workflow writes no `approved_head` and sends
            # no outcomes): merged as the table was pinned to merge, the stay's head or it with
            # only the base merged on top, as the release before the gate did (estate-gitops#464:
            # an item started on a version 8 table merges, never sent back to its fix). A level
            # 9 stay the release before the gate opened, on a table whose merging takes no
            # `unreviewed`, has the same shape and is merged as that release merges it; every
            # stay a level 9 workflow opens from here on names `approved_head`.
            if not self._reviewed(token, repository, pull, reviewed):
                return Observation("moved", seen)
        elif not bound or pull.head != authorized:
            if isinstance(takes, list) and UNREVIEWED in takes:
                # Reviewed for its diff since the last verdict's commit; a head that commit is
                # itself (a review gave it findings, or held it, and none approved it) is
                # reviewed whole: a diff of a commit with itself shows nothing to review.
                diff = isinstance(reviewed, str) and reviewed != pull.head
                since = {"since": reviewed} if diff else {}
                return Observation(UNREVIEWED, {**seen, **since})
            if bound:  # a table whose merging takes no `unreviewed`: back to its checks
                return Observation("moved", seen)
            return self._stuck("no review approved the head to merge", **seen)
        queue = self._queue(token, repository, pull)
        probe = call.get("cause") == LIMIT_STATUS and (
            stay.get(MERGE_QUEUE) is True or QUEUED in stay
        )
        if probe and queue is None:
            # The merging limit's probe of a queue's stay only reads (sy-merge-queue-v3): a base
            # that no longer requires a queue is never merged into, nor its branch updated, here.
            why = (
                f"head {pull.head} is not merged, and its base no longer requires the merge"
                " queue it was enqueued in; the merging limit merges nothing"
            )
            if isinstance(takes, list) and NO_PROGRESS in takes:
                return Observation(NO_PROGRESS, {**seen, "finding": why, "reason": why})
            return _waiting(why, **seen)
        if queue is not None:
            looked = self._queued(call, target, token, pull, queue, stay, seen)
            if looked is not None:
                return looked
        if pull.mergeable is False:
            return self._stuck(f"merge conflict with {pull.base}", **seen)
        if pull.mergeable is None or pull.mergeable_state == "unknown":
            return _waiting("GitHub has not said yet whether it merges", **seen)
        # The refusals counted before this look; none once it requests a branch update at all.
        before = stay.get(REFUSALS)
        # A branch update (GitHub says the head is behind, or the limit's retry asks for one)
        # is the direct merge's only: the queue tests the head on the base itself, and an
        # update would change the approved head, and its checks and review with it.
        behind = queue is None and pull.mergeable_state == "behind"
        if behind or (queue is None and call.get("action") == UPDATE_BRANCH_ACTION):
            before = {"head": pull.head, "count": 0}
            if self._update(call, token, repository, pull):
                return _waiting("branch updated from its base", **seen)
            if behind:
                return _waiting("branch update under way", **seen)
        ran: dict[str, Check] = {}
        every: list[Check] = []
        wanted: list[str] = []
        state, names, named = self._checks(token, target, pull, ran, every=every, wanted_out=wanted)
        forgiven: list[str] = []
        if state == "red" and quarantined_only(
            self._port, self._flakes, call, token, target, pull, names, ran, every
        ):
            # Failing on quarantined tests only: those checks count as passed, as in checking.
            others = [name for name in wanted if name not in names]
            done = all(name in ran and ran[name].done for name in others)
            if not any(ran[name].failed for name in others if name in ran):
                forgiven = sorted(names)
                state, names = ("green" if done else "pending"), wanted
        # A head green here only by quarantine still has a red check on GitHub: a merge GitHub
        # will not make (the check required, `blocked`) is no change the item's fix can clear,
        # so it is never `conflict` (sent to a fix); it is a person's (finding
        # quarantine-does-not-unblock).
        stuck = (
            self._stuck if not forgiven else functools.partial(self._quarantined, takes, forgiven)
        )
        if state == "red":
            return Observation(
                "conflict", {**seen, **named, **self._red(call, token, target, pull, names)}
            )
        if state == "pending":
            return _waiting("checks pending on the head to merge", **seen)
        if self._flakes is not None:
            try:
                self._flakes.file_tickets(str(call["tenant"]), str(call["item"]), repository)
            except Exception:
                return _waiting(OWED, **seen)  # filed on the next look, before any merge
        if queue is not None:  # GitHub merges it through the queue, never directly
            return self._enqueue(call, target, repository, pull, queue, seen)
        if pull.mergeable_state == BLOCKED:
            return self._unmergeable(call, stay, pull, seen, stuck)
        if pull.mergeable_state not in MERGEABLE_STATES:
            return stuck(f"GitHub will not merge: {pull.mergeable_state}", **seen)
        try:
            merged = self._port.merge(token, repository, pull.number, pull.head, self._method)
        except GitHubError as error:
            if error.status not in (405, 409, 422):
                raise
            # GitHub would not. Look again before saying why: it may be merged by now (this
            # call delivered twice), or the head moved under the call.
            now = self._port.find_pull(token, repository, target.branch_of(call["item"]))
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
                return stuck(f"merge refused: {error.said}", **seen, **refusals)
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
        marked: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._port, self._prefix, self._unique = port, scratch_prefix, unique
        # Whether an item (tenant, item) is planned read-only: a non-code item (sy-noncode-route)
        # is never pushed, so its planning reads the repository and writes no ref.
        self._marked = marked

    def many(
        self, needs: list[Need], lane: Lane, key: tuple[str, str, int]
    ) -> dict[Need, ProbeResult]:
        """The needs of one item's planning (`preflight.MANY`): read-only for a marked item."""
        read = self._marked is not None and self._marked(key[0], key[1])
        probe = self.read if read else self
        return {need: probe(need, lane) for need in needs}

    def commit_of(self, repository: str, ref: str) -> str | None:
        """The commit `ref` names in `repository` now: a branch's head, or the full commit id
        itself when the repository has it; None when it names neither."""
        token = self._port.token(repository, {"contents": "read"})
        for head in self._port.refs(token, repository, f"heads/{ref}"):  # by prefix
            if head.name == f"refs/heads/{ref}":
                return head.sha
        if not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", ref):
            return None
        try:
            self._port.parents(token, repository, ref)
        except GitHubError as error:
            if error.status in (404, 422):
                return None
            raise
        return ref

    def read(self, need: Need, lane: Lane) -> ProbeResult:
        """The repository read with a read-only token: no ref is created, moved or deleted."""
        declared = lane.repositories.get(need.name) if need.kind == REPOSITORY else None
        if declared is None:
            return ProbeResult(False, f"lane {lane.name} declares no repository for {need.text}")
        try:
            token = self._port.token(need.name, {"contents": "read"})
            if token.permissions.get("contents") not in ("read", "write"):
                return ProbeResult(False, f"the token for {need.name} lacks contents")
            heads = self._port.refs(token, need.name, "heads")
        except GitHubError as error:
            return ProbeResult(False, str(error))
        if not heads:
            return ProbeResult(False, f"{need.name} has no branch to read")
        return ProbeResult(True, f"read {len(heads)} branch(es) of {need.name}, wrote nothing")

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
