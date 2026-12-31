"""Acceptance (SY-V3-GITHUB-PORT): checking, merging and the repository probe run on the GitHub
port.

Our code is real throughout: the adapters, the HTTP client, and for the last test the item
workflow on the engine's test server. GitHub is the strict fake of `tests/fake_github.py`,
served over real HTTP and held to GitHub's published API description; every test ends by
asking it for violations. No test waits a fixed time.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import pathlib
import random
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import Mock

import pytest

from sortyard.engine import Registry
from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel.capabilities import Need, load
from sortyard.kernel.item import APPROVED as APPROVED_HEAD
from sortyard.kernel.item import LIMIT_STATUS, Owner, register, send_outcome, start_item
from sortyard.kernel.preflight import Probe
from sortyard.lane.github import (
    CI_OWNER,
    CONFLICTED,
    MERGE_OWNER,
    UNMERGEABLE,
    UNMERGEABLE_LOOKS,
    CiAdapter,
    GitHub,
    GitHubError,
    HttpGitHub,
    MergeAdapter,
    Pull,
    RepositoryProbe,
    Target,
    Token,
    branch_of,
    observe_external_merge,
    refused,
)
from sortyard.lane.retry import Policy
from sortyard.services import check_output
from sortyard.services.check_output import (
    CAP,
    ENTRIES,
    ENTRY,
    LEAST,
    NO_ROOM,
    WRAP,
    CheckOutput,
    clip,
    field,
)
from sortyard.services.check_output import entry as entry_of
from tests import runtime_harness
from tests.fake_github import APP_ID, KEY, PEM, FakeGitHub, FakePull, FakeRepo, Fault, serving
from tests.kernel_db import database
from tests.kernel_harness import Owners, until
from tests.pg import requires_postgres
from tests.verify_table import verify_table

TENANT = "acme"
REPO = "walwarden/app"
ITEM = "ITEM-1"
BRANCH = "sortyard/ITEM-1"
DIGEST = "sha256:" + "c3" * 32


@pytest.mark.parametrize(
    ("checked_changes", "pull_changes"),
    [
        ({}, {}),
        ({"pull": None}, {}),
        ({"checks": ["wrong-check"]}, {}),
        ({"head": "f" * 40}, {}),
        ({}, {"merged": False}),
        ({}, {"open": True}),
        ({}, {"number": 16}),
        ({}, {"base": "main"}),
        ({}, {"base_repository": "walwarden/other"}),
        ({}, {"head_ref": "another-branch"}),
        ({}, {"head_repository": "walwarden/fork"}),
        ({}, {"head": "f" * 40}),
        ({}, {"merge_sha": None}),
        ({}, {"merge_sha": "not-a-commit"}),
    ],
)
def test_external_merge_only_acknowledges_the_exact_green_pull(
    checked_changes: dict[str, Any], pull_changes: dict[str, Any]
) -> None:
    head, commit, number = "a" * 40, "b" * 40, 15
    target = Target(REPO, "release/staging", checks=("check",))
    checked = {"head": head, "pull": number, "checks": ["check"], **checked_changes}
    pull = Pull(
        number=number,
        head=head,
        base=target.base,
        open=False,
        merged=True,
        mergeable=None,
        mergeable_state="unknown",
        merge_sha=commit,
        head_ref=BRANCH,
        head_repository=REPO,
        base_repository=REPO,
    )
    github = Mock(spec_set=("token", "pull"))
    github.pull.return_value = replace(pull, **pull_changes)

    result = observe_external_merge(github, target, BRANCH, head, checked)

    if checked_changes:
        assert result is None
        github.token.assert_not_called()
        return
    github.token.assert_called_once_with(REPO, {"pull_requests": "read"})
    github.pull.assert_called_once_with(github.token.return_value, REPO, number)
    assert result == (
        None
        if pull_changes
        else {
            "outcome": "merged",
            "detail": {"head": head, "pull": number, "sha": commit, "source": "external"},
        }
    )


LANE = load(
    f"""
version = 1
lane = "walwarden"
resolver = "platform"
runner-pool = "walwarden-runners"

[images]
worker = "registry.test/walwarden/worker@{DIGEST}"
ci = "registry.test/walwarden/ci@{DIGEST}"

[[repositories]]
name = "walwarden/app"

[[repositories]]
name = "walwarden/deploy"
workflow-files = true
"""
)


@dataclass
class World:
    fake: FakeGitHub
    port: CheckOutput
    repo: FakeRepo
    checks: tuple[str, ...] | None = None  # the checks the lane names for the repository

    def target_of(self, tenant: str, item: str) -> Target:
        assert tenant == TENANT
        return Target(REPO, "main", checks=self.checks)

    def open(self, item: str = ITEM) -> FakePull:
        """What the executor leaves behind: the item's branch pushed and its pull request."""
        self.fake.push(self.repo, branch_of(item))
        token = self.port.token(REPO, {"pull_requests": "write", "contents": "read"})
        self.port.open_pull(token, REPO, branch=branch_of(item), base="main", title=item)
        return self.repo.pull_of(branch_of(item))

    def calls(self, operation: str) -> int:
        return len(self.fake.seen(operation))


@contextmanager
def world() -> Iterator[World]:
    fake = FakeGitHub(APP_ID, KEY.public_key())
    with serving(fake) as url:
        # A lost read is tried again at once: no test waits (tests/test_github_retry.py).
        port = CheckOutput(APP_ID, PEM, base_url=url, sleep=lambda seconds: None)
        yield World(fake, port, fake.repo(REPO))
    fake.verify()


def call(
    state: str, *, item: str = ITEM, action: str | None = None, **detail: Any
) -> dict[str, Any]:
    owner = verify_table().state(state).owner
    return {
        "item": item,
        "tenant": TENANT,
        "state": state,
        "owner": owner,
        "dispatch": 4,
        "attempt": 1,
        "cause": "outcome",
        "action": action,
        "detail": detail,
    }


def approved_call(state: str, **detail: Any) -> dict[str, Any]:
    """A merge stay as the item's workflow records it: naming the head a review approved (R9),
    here the stay's head unless the test names another (or none)."""
    if "head" in detail:
        detail = {APPROVED_HEAD: detail["head"], **detail}
    return call(state, **detail)


def test_the_ci_adapter_answers_green_red_and_nothing_while_pending() -> None:
    """The ci-adapter answers green, red with the failing checks, and nothing while a required
    check is pending."""
    with world() as w:
        ci = CiAdapter(w.port, w.target_of)
        checking = call("checking")
        # No pull request yet: nothing, and the look says what it waits on.
        assert ci(checking) is None
        assert "sortyard/ITEM-1" in ci.observe(checking).detail["waiting"]

        w.fake.protect(w.repo, "main", ["test", "lint"])
        pull = w.open()
        # Required checks that have not reported, then one that passed and one that has not
        # reported, then one still running: never green.
        assert ci(checking) is None
        w.fake.check(w.repo, pull.head, "test")
        w.fake.check(w.repo, pull.head, "optional")
        assert ci(checking) is None
        w.fake.check(w.repo, pull.head, "lint", None)
        assert ci(checking) is None
        look = ci.observe(checking)
        assert look.outcome is None and look.reply() is None and look.detail["head"] == pull.head

        # Every required check passed: green, whatever a check that is not required says.
        w.fake.check(w.repo, pull.head, "lint")
        w.fake.check(w.repo, pull.head, "optional", "failure")
        green = ci(checking)
        assert green is not None and green["outcome"] == "green"
        assert green["detail"]["head"] == pull.head and green["detail"]["checks"] == [
            "lint",
            "test",
        ]
        # The same call delivered again, and the poller's look, give the same answer.
        assert ci(checking) == green == ci.observe(checking).reply()

        # A required check failed: red at once, naming it, though another is still running.
        w.fake.check(w.repo, pull.head, "lint", "failure")
        w.fake.check(w.repo, pull.head, "test", None)
        red = ci(checking)
        assert red is not None and red["outcome"] == "red"
        assert red["detail"]["failed"] == ["lint"] and "lint" in red["detail"]["finding"]
        # The finding is the same for the same failing checks on a later commit, so the
        # workflow can tell a fix that changed nothing; and differs when the failure differs.
        head = w.fake.push(w.repo, BRANCH)
        # (A cancelled run is not red: it is re-run, tests/test_ci_cancelled_rerun.py.)
        for conclusion in ("timed_out", "action_required"):
            w.fake.check(w.repo, head, "lint", conclusion)
            again = ci(checking)
            assert again is not None and again["detail"]["finding"] == red["detail"]["finding"]
            assert again["detail"]["head"] == head
        w.fake.check(w.repo, head, "test", "failure")
        both = ci(checking)
        assert both is not None and both["detail"]["failed"] == ["lint", "test"]
        assert both["detail"]["finding"] != red["detail"]["finding"]
        # Skipped and neutral count as passed.
        w.fake.check(w.repo, head, "test", "skipped")
        w.fake.check(w.repo, head, "lint", "neutral")
        assert (ci(checking) or {})["outcome"] == "green"


def test_a_red_head_behind_its_base_is_updated_and_checked_again_before_red_is_answered() -> None:
    """SY-V3-RED-FIXED-ON-BASE: a red head whose branch is behind its base is brought up to date
    from the base, and the stay waits for the checks of the new head, so a check whose cause is
    already fixed on the base goes green with no fix. A red head GitHub will not update is
    answered red at once: with the failing checks' finding when it is up to date, and with the
    conflict's finding when it conflicts with its base, so its fix merges the base."""
    with world() as w:
        w.checks = ("pr-tests",)
        ci = CiAdapter(w.port, w.target_of)
        checking = call("checking")
        pull = w.open()
        red_head = pull.head
        w.fake.check(w.repo, red_head, "pr-tests", "failure")
        # Up to date with its base: GitHub has nothing to update (422), so red at once.
        red = ci(checking)
        assert red is not None and red["outcome"] == "red" and red["detail"]["head"] == red_head
        assert red["detail"]["failed"] == ["pr-tests"] and pull.updates == 0

        # The cause is fixed on the base: the base moves on. The branch is updated and the
        # stay waits; GitHub takes the update and the head moves only later.
        w.fake.push(w.repo, "main")
        w.fake.slow_updates = True
        look = ci.observe(checking)
        assert look.outcome is None and "updated from its base" in look.detail["waiting"]
        assert look.detail["failed"] == ["pr-tests"] and look.detail["head"] == red_head
        assert pull.updates == 1 and pull.head == red_head
        assert w.fake.seen("pulls/update-branch")[1].body == {"expected_head_sha": red_head}
        # A look while the update has not landed: GitHub refuses a second one (422), so it is
        # red on the old head. That costs a fix round, not a stall: a fix that finds nothing
        # to change goes back to checking (the item workflow test below).
        again = ci(checking)
        assert again is not None and again["outcome"] == "red" and pull.updates == 1
        landed = w.fake.land(w.repo, pull)
        # The new head's check has not reported: nothing. Then it passes: green on it.
        assert ci(checking) is None
        w.fake.check(w.repo, landed, "pr-tests")
        green = ci(checking)
        assert green is not None and green["outcome"] == "green"
        assert green["detail"]["head"] == landed and pull.updates == 1

        # Still red on the updated head: red, with the same finding as before, so a fix that
        # changed nothing sees that finding come back in its history (SY-DEC-034).
        w.fake.check(w.repo, landed, "pr-tests", "failure")
        still = ci(checking)
        assert still is not None and still["outcome"] == "red"
        assert still["detail"]["finding"] == red["detail"]["finding"]

        # Behind and in conflict with its base: GitHub cannot update it, so red at once, and
        # the finding is the conflict (the fix merges the base: a new head, checked afresh),
        # not the old head's failure again (SY-DEC-040 P2).
        w.fake.push(w.repo, "main")
        pull.conflict = True
        # The refusal alone is not evidence of a conflict: the pull request is read again, and
        # while GitHub has not computed whether it merges, the stay waits.
        pull.computing = 2  # the first read and the read after the refusal
        look = ci.observe(checking)
        assert look.outcome is None and "not computed" in look.detail["waiting"]
        # A head that moved between the two reads: the stay waits and looks again.
        real_find = w.port.find_pull
        reads: list[int] = []

        def moving(*args: Any) -> Any:
            found = real_find(*args)
            reads.append(1)
            if len(reads) == 2 and found is not None:
                return dataclasses.replace(found, head="f" * 40)
            return found

        setattr(w.port, "find_pull", moving)  # noqa: B010 (a stub in place of the method)
        look = ci.observe(checking)
        assert look.outcome is None and "moved" in look.detail["waiting"]
        setattr(w.port, "find_pull", real_find)  # noqa: B010
        # Read again as conflicting: the conflict's finding, the red checks kept as evidence
        # only (no `failed`, which would ask the fix to reproduce them).
        conflicted = ci(checking)
        assert conflicted is not None and conflicted["outcome"] == "red"
        assert conflicted["detail"]["finding"] == CONFLICTED + landed
        assert conflicted["detail"]["finding"] != red["detail"]["finding"]
        assert conflicted["detail"]["red_checks"] == ["pr-tests"]
        assert "failed" not in conflicted["detail"] and pull.updates == 1


def test_a_base_branch_with_no_protection_takes_every_check_run_of_the_head() -> None:
    """A repository whose base branch has no protection: every check run of the head counts,
    and there must be one; checks the lane names are the ones that count instead."""
    with world() as w:
        ci = CiAdapter(w.port, w.target_of)
        checking = call("checking")
        pull = w.open()
        # No check has reported: nothing to call green.
        assert ci(checking) is None
        w.fake.check(w.repo, pull.head, "test")
        w.fake.check(w.repo, pull.head, "docs", None)
        assert ci(checking) is None
        w.fake.check(w.repo, pull.head, "docs")
        green = ci(checking)
        assert green is not None and green["outcome"] == "green"
        assert green["detail"]["checks"] == ["docs", "test"]
        # None configured: the names are GitHub's, and the detail says so (listItemRuns
        # withholds them).
        assert green["detail"]["checks_configured"] is False
        w.fake.check(w.repo, pull.head, "docs", "failure")
        red = ci(checking)
        assert red is not None and (red["outcome"], red["detail"]["failed"]) == ("red", ["docs"])
        assert red["detail"]["checks_configured"] is False
        # A pull request against another base than the item's is not this item's change.
        other = CiAdapter(w.port, lambda tenant, item: Target(REPO, "release"))
        assert other(checking) is None and "main" in other.observe(checking).detail["waiting"]

        # The lane names the checks: one that has not reported is waited for although every
        # run there is has passed, and a run that is not named does not count.
        w.checks = ("build", "test")
        w.fake.check(w.repo, pull.head, "docs")
        assert ci(checking) is None
        w.fake.check(w.repo, pull.head, "build")
        w.fake.check(w.repo, pull.head, "docs", "failure")
        named = ci(checking)
        assert named is not None and named["outcome"] == "green"
        assert named["detail"]["checks"] == ["build", "test"]
        assert named["detail"]["checks_configured"] is True
        # The lane says the repository runs no checks on a pull request: green at once.
        w.checks = ()
        bare = w.open("ITEM-2")
        none = ci(call("checking", item="ITEM-2"))
        assert none is not None and none["outcome"] == "green" and none["detail"]["checks"] == []
        assert none["detail"]["head"] == bare.head and not w.repo.runs.get(bare.head)


def test_the_latest_run_of_a_check_is_the_one_that_counts() -> None:
    """Several runs of one check name on a commit: the latest decides, wherever it is listed."""
    with world() as w:
        ci = CiAdapter(w.port, w.target_of)
        merge = MergeAdapter(w.port, w.target_of)
        checking = call("checking")
        w.fake.protect(w.repo, "main", ["test"])
        pull = w.open()

        def outcome() -> str | None:
            return ci.observe(checking).outcome

        # Failed, then run again and passed: green, also when GitHub lists the newer run first.
        w.fake.check(w.repo, pull.head, "test", "failure")
        w.fake.check(w.repo, pull.head, "test", again=True)
        assert outcome() == "green"
        w.fake.check(w.repo, pull.head, "test", "failure")
        w.fake.check(w.repo, pull.head, "test", again=True, listed_first=True)
        assert outcome() == "green"
        # Passed, then run again and running: pending. Then that run fails: red.
        w.fake.check(w.repo, pull.head, "test", None, again=True, listed_first=True)
        assert outcome() is None
        assert merge(approved_call("merging", head=pull.head)) is None
        w.fake.check(w.repo, pull.head, "test")
        w.fake.check(w.repo, pull.head, "test", "failure", again=True, listed_first=True)
        assert outcome() == "red"
        assert len(w.repo.runs[pull.head]) == 2 and w.calls("pulls/merge") == 0


def test_the_merge_adapter_merges_once_refuses_a_moved_head_reports_a_conflict_and_updates() -> (
    None
):
    """The merge-adapter merges once, refuses a moved head, reports a conflict and updates a
    branch that is behind."""
    with world() as w:
        merge = MergeAdapter(w.port, w.target_of)
        w.fake.protect(w.repo, "main", ["test"], strict=True)
        pull = w.open()
        reviewed = pull.head
        w.fake.check(w.repo, reviewed, "test")
        merging = approved_call("merging", head=reviewed)

        # A conflict: GitHub reports the branch cannot be merged.
        pull.conflict = True
        conflict = merge(merging)
        assert conflict is not None and conflict["outcome"] == "conflict"
        assert isinstance(conflict["detail"]["finding"], str) and conflict["detail"]["finding"]
        assert merge(merging) == conflict
        pull.conflict = False

        # The head moved after the review: not merged; `moved`, with both commits. The same
        # for a call that carries no reviewed head at all.
        head = w.fake.push(w.repo, BRANCH)
        w.fake.check(w.repo, head, "test")
        moved = merge(merging)
        assert moved is not None and moved["outcome"] == "moved"
        assert (moved["detail"]["reviewed"], moved["detail"]["head"]) == (reviewed, head)
        assert merge(merging) == moved == merge.observe(merging).reply()
        # R9: a stay that names no approved head never merges, nor falls back to its head.
        none: dict[str, Any] = {APPROVED_HEAD: None}
        unreviewed = merge(call("merging", **none))
        assert unreviewed is not None and unreviewed["outcome"] == "conflict"
        # A stay of a table before level 9 (no approved head, no outcomes) is looked at as it
        # was pinned to be: no reviewed head, so the head moved (estate-gitops#464).
        legacy = merge(call("merging"))
        assert legacy is not None and legacy["outcome"] == "moved"
        assert w.calls("pulls/merge") == 0 and not pull.merged and pull.merges == 0

        # Reviewed again at the new head, and the base moved on: behind. The branch is updated
        # at once. GitHub takes the update and the head moves only later; a look in between
        # starts no second update and merges nothing.
        merging = approved_call("merging", head=head)
        w.fake.push(w.repo, "main")
        w.fake.slow_updates = True
        assert merge(merging) is None
        assert pull.updates == 1 and pull.head == head
        assert merge(merging) is None and merge.observe(merging).outcome is None
        assert pull.updates == 1 and w.calls("pulls/merge") == 0
        landed = w.fake.land(w.repo, pull)
        # The head is now a merge of the base on top of the reviewed commit: a new head, which
        # the stay's approval does not cover (R9): not merged, back to its checks.
        moved = merge(merging)
        assert moved is not None and moved["outcome"] == "moved"
        # Reviewed again and approved at the landed head; its checks have not run: wait.
        merging = approved_call("merging", head=landed)
        waiting = merge.observe(merging)
        assert waiting.outcome is None and "checks" in waiting.detail["waiting"]
        assert w.calls("pulls/merge") == 0
        w.fake.check(w.repo, landed, "test", None)
        assert merge(merging) is None
        w.fake.check(w.repo, landed, "test")
        # GitHub does not know yet whether it merges: nothing; then it does.
        pull.computing = 1
        assert merge(merging) is None
        assert w.calls("pulls/merge") == 0
        merged = merge.observe(merging).reply()
        assert merged is not None and merged["outcome"] == "merged"
        assert merged["detail"]["sha"] == w.repo.refs["refs/heads/main"] == pull.merge_sha
        assert (merged["detail"]["reviewed"], merged["detail"]["head"]) == (landed, landed)
        assert w.fake.seen("pulls/merge")[0].body == {"sha": landed, "merge_method": "squash"}
        # The same call delivered again answers merged and does not merge again.
        again = merge(merging)
        assert again is not None and again["outcome"] == "merged"
        assert again["detail"]["sha"] == merged["detail"]["sha"]
        assert pull.merges == 1 and pull.updates == 1 and w.calls("pulls/merge") == 1


def test_any_commit_on_top_of_the_approved_one_is_a_moved_head() -> None:
    """Only the approved head merges (R9): a merge of the base on top of it is a new head, as
    any other commit is, and asks for another review (sy-refusal-after-findings-waive)."""

    def look(arrange: Callable[[World, FakePull, str], None]) -> tuple[World, Mapping[str, Any]]:
        with world() as w:
            pull = w.open()
            reviewed = pull.head
            arrange(w, pull, reviewed)
            w.fake.check(w.repo, pull.head, "test")
            reply = MergeAdapter(w.port, w.target_of)(approved_call("merging", head=reviewed))
        assert reply is not None
        return w, reply

    def base_merges(count: int) -> Callable[[World, FakePull, str], None]:
        def arrange(w: World, pull: FakePull, reviewed: str) -> None:
            for _ in range(count):
                base = w.fake.push(w.repo, "main")
                w.fake.push(w.repo, BRANCH, parents=[pull.head, base])

        return arrange

    def merge_of_another_branch(w: World, pull: FakePull, reviewed: str) -> None:
        other = w.fake.push(w.repo, "feature")
        w.fake.push(w.repo, BRANCH, parents=[reviewed, other])

    def commit_on_a_base_merge(w: World, pull: FakePull, reviewed: str) -> None:
        base_merges(1)(w, pull, reviewed)
        w.fake.push(w.repo, BRANCH)

    def base_merge_on_another_commit(w: World, pull: FakePull, reviewed: str) -> None:
        w.fake.push(w.repo, BRANCH)
        base_merges(1)(w, pull, reviewed)

    def reviewed_as_second_parent(w: World, pull: FakePull, reviewed: str) -> None:
        w.fake.push(w.repo, BRANCH, parents=[w.fake.push(w.repo, "main"), reviewed])

    for arrange in (
        base_merges(1),
        base_merges(2),
        base_merges(11),
        merge_of_another_branch,
        commit_on_a_base_merge,
        base_merge_on_another_commit,
        reviewed_as_second_parent,
    ):
        w, reply = look(arrange)
        pull = w.repo.pull_of(BRANCH)
        assert reply["outcome"] == "moved", arrange
        assert reply["detail"]["head"] == pull.head != reply["detail"]["reviewed"]
        assert w.calls("pulls/merge") == 0 and not pull.merged


def test_a_table_that_takes_unreviewed_merges_only_the_commit_its_review_saw() -> None:
    """Trust T2: the merge adapter reads the reviewed commit from the item's record, not from
    the stay (whose head after a fix is the fix's). A commit on top of it is unreviewed (with
    the reviewed commit as `since`, for a review of that diff); merges of the base alone on top
    merge, recording the reviewed commit; no review at all is unreviewed. A table whose merging
    does not take unreviewed reads the stay's head, as before."""
    takes = ["conflict", "merged", "moved", "unreviewed"]

    def look(
        arrange: Callable[[World, FakePull, str], None], reviewed: str | None = "", **stay: Any
    ) -> Mapping[str, Any]:
        with world() as w:
            pull = w.open()
            first = pull.head
            arrange(w, pull, first)
            w.fake.check(w.repo, pull.head, "test")
            record = first if reviewed == "" else reviewed
            adapter = MergeAdapter(w.port, w.target_of, reviewed_of=lambda tenant, item: record)
            # The stay names the fix's head, as it does after checking-after-fix; an approved
            # head given empty is the first (reviewed) commit, as the workflow records it.
            if stay.get("approved_head") == "":
                stay = {**stay, "approved_head": first}
            stay.setdefault("approved_head", None)  # the workflow named no approval
            reply = adapter(approved_call("merging", head=pull.head, **stay))
        assert reply is not None
        return reply

    def fix(w: World, pull: FakePull, reviewed: str) -> None:
        w.fake.push(w.repo, BRANCH)

    def base_merge(w: World, pull: FakePull, reviewed: str) -> None:  # GitHub's branch update
        w.fake.push(w.repo, "main")
        w.fake.land(w.repo, pull)

    def pushed_merge(w: World, pull: FakePull, reviewed: str) -> None:  # a worker's own merge
        w.fake.push(w.repo, BRANCH, parents=[pull.head, w.fake.push(w.repo, "main")])

    def nothing(w: World, pull: FakePull, reviewed: str) -> None:
        return None

    unreviewed = look(fix, outcomes=takes)
    assert unreviewed["outcome"] == "unreviewed"
    assert unreviewed["detail"]["since"] == unreviewed["detail"]["reviewed"]
    assert unreviewed["detail"]["reviewed"] != unreviewed["detail"]["head"]
    # sy-refusal-after-findings-waive (R9): the stay's recorded approved head is the merge's
    # sole authorization; a base update's merge on top of it is a new head, reviewed first.
    based = look(base_merge, outcomes=takes, approved_head="")
    assert based["outcome"] == "unreviewed"
    # A merge of the base a worker pushed can hold any edit: it is reviewed (T2 review, P1).
    assert look(pushed_merge, outcomes=takes)["outcome"] == "unreviewed"
    same = look(nothing, outcomes=takes, approved_head="")
    assert same["outcome"] == "merged" and same["detail"]["reviewed"] == same["detail"]["head"]
    # No approved head recorded for the stay: reviewed, though the last verdict was on it.
    assert look(nothing, outcomes=takes)["outcome"] == "unreviewed"
    never = look(nothing, None, outcomes=takes)
    assert never["outcome"] == "unreviewed" and "since" not in never["detail"]
    # An older table: the stay's head no longer stands for the review (R9); with no approved
    # head recorded it is never merged, and is put to a person.
    older = look(fix, outcomes=["conflict", "merged", "moved"])
    assert older["outcome"] == "conflict" and "no review approved" in older["detail"]["finding"]


def test_what_cannot_clear_by_itself_in_merging_answers_conflict_with_a_stable_finding() -> None:
    """A pull request GitHub will not merge until someone changes it answers `conflict` with
    the same finding on every look; what clears by itself is waited for; a merge made
    elsewhere answers merged."""
    findings: dict[str, str] = {}

    def stuck(name: str, w: World, adapter: MergeAdapter, asked: Mapping[str, Any]) -> None:
        merges = w.calls("pulls/merge")
        first, second = adapter(asked), adapter.observe(asked).reply()
        assert first is not None and first["outcome"] == "conflict", name
        assert first == second
        finding = first["detail"]["finding"]
        for sha in w.repo.commits:
            assert sha not in finding
        findings[name] = finding
        assert w.calls("pulls/merge") == merges + (2 if name == "method" else 0)

    with world() as w:
        merge = MergeAdapter(w.port, w.target_of)
        stuck("no pull request", w, merge, approved_call("merging", head="0" * 40))
        pull = w.open()
        merging = approved_call("merging", head=pull.head)
        w.fake.check(w.repo, pull.head, "test")
        elsewhere = MergeAdapter(w.port, lambda tenant, item: Target(REPO, "release"))
        stuck("base", w, elsewhere, merging)
        pull.draft = True
        stuck("draft", w, merge, merging)
        pull.draft = False
        w.fake.granted["walwarden"]["actions"] = "read"
        log = b"=== short test summary info ===\nFAILED tests/t.py::test_db - JSONDecodeError\n"
        w.fake.check(w.repo, pull.head, "test", "failure", log=log, steps=[("pytest", "failure")])
        stuck("checks", w, merge, merging)
        red = (CiAdapter(w.port, w.target_of)(call("checking")) or {})["detail"]
        assert findings["checks"] == red["finding"]
        # The fix sees the failed step and tests as it would from checking (one read per run).
        detail = merge(merging)["detail"]  # type: ignore[index]
        assert detail["output"] == red["output"] and detail["failed"] == ["test"]
        (failed,) = detail["output"]["checks"]
        assert failed["failure"]["failed_steps"] == ["pytest"]
        assert failed["failure"]["failed_tests"] == [
            {"test": "tests/t.py::test_db", "error": "JSONDecodeError"}
        ]
        assert w.calls("actions/download-job-logs-for-workflow-run") == 1
        w.fake.check(w.repo, pull.head, "test")
        w.repo.methods = {"merge", "rebase"}
        # GitHub refuses the merge (405) with the head unchanged: read again from the start
        # twice, and the third refusal of the same head in a row is the finding.
        stays = Stays()
        keeping = MergeAdapter(w.port, w.target_of, count=stays.count)
        assert keeping(stays.read(merging)) is None and keeping(stays.read(merging)) is None
        stuck("method", w, keeping, stays.read(merging))
        assert w.calls("pulls/merge") == 4 and not pull.merged
        w.repo.methods.add("squash")
        pull.open = False
        stuck("closed", w, merge, merging)
        pull.open = True
        assert len(set(findings.values())) == 6

        # A check the base requires has not reported: that clears by itself; no finding.
        w.fake.protect(w.repo, "main", ["test", "lint"])
        assert merge(merging) is None
        w.fake.check(w.repo, pull.head, "lint")
        # A commit lands between the look and the merge call: GitHub refuses, nothing merged,
        # and it is not called a conflict; the next look calls it moved.
        calls = w.calls("pulls/merge")
        racing = MergeAdapter(_MovesHead(w), w.target_of)
        assert racing(merging) is None
        assert w.calls("pulls/merge") == calls + 1 and not pull.merged
        late = merge(merging)
        assert late is not None and late["outcome"] == "moved"
        # The action `update-branch` asks for an update even when GitHub does not call the
        # branch behind; GitHub having nothing to update is not an error, and the merge goes on.
        merging = approved_call("merging", head=pull.head, action="update-branch")
        w.fake.check(w.repo, pull.head, "lint")
        updates = w.calls("pulls/update-branch")
        # The same call delivered twice at once: the second merge call is refused because the
        # first one merged. Both answer merged; GitHub merged once.
        twice = MergeAdapter(_MergesTwice(w.port), w.target_of, method="merge")
        merged = twice(merging)
        assert merged is not None and merged["outcome"] == "merged"
        assert merged["detail"]["sha"] == pull.merge_sha and pull.merges == 1
        assert w.calls("pulls/update-branch") == updates + 1 and pull.updates == 0
        assert w.fake.seen("pulls/merge")[-1].body["merge_method"] == "merge"

        # Merged by someone else, at a head that was never reviewed: merged, with both commits
        # in the detail, and no merge call.
        w.repo.required.clear()
        w.checks = ()
        other = w.open("ITEM-2")
        token = w.port.token(REPO, {"contents": "write"})
        sha = w.port.merge(token, REPO, other.number, other.head, "merge")
        calls = w.calls("pulls/merge")
        found = merge(approved_call("merging", item="ITEM-2", head="0" * 40))
        assert found is not None and found["outcome"] == "merged"
        assert found["detail"] == {
            "pull": other.number,
            "head": other.head,
            "reviewed": "0" * 40,
            "sha": sha,
        }
        assert w.calls("pulls/merge") == calls
        # A repository the lane says runs no checks: an approved head merges with none.
        third = w.open("ITEM-3")
        bare = merge(approved_call("merging", item="ITEM-3", head=third.head))
        assert bare is not None and bare["outcome"] == "merged" and third.merges == 1


class _Wrapped:
    """The real port, with one call changed by a subclass."""

    def __init__(self, port: GitHub) -> None:
        self._port = port

    def __getattr__(self, name: str) -> Any:
        return getattr(self._port, name)


class _MovesHead(_Wrapped):
    """A commit, with its check passed, lands on the branch just before each merge call."""

    def __init__(self, world: World) -> None:
        super().__init__(world.port)
        self._world = world

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        moved = self._world.fake.push(self._world.repo, BRANCH)
        for name in ("test", "lint"):
            self._world.fake.check(self._world.repo, moved, name)
        return self._port.merge(token, repository, number, head, method)


class _Refuses(_Wrapped):
    """The merge is refused (405); the pull request read again has the given mergeable_state."""

    def __init__(self, port: GitHub, state: str, world: World | None = None) -> None:
        super().__init__(port)
        self._state = state
        self._world = world
        self.refused = False

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        self.refused = True
        if self._world is not None:
            # Another pull request merges into the strict base while this merge is attempted.
            self._world.fake.push(self._world.repo, "main")
        raise GitHubError(405, "PUT", "merge", "Base branch was modified")

    def find_pull(self, token: Token, repository: str, branch: str) -> Any:
        found = self._port.find_pull(token, repository, branch)
        if self.refused and found is not None:
            return dataclasses.replace(found, mergeable_state=self._state)
        return found


class _RefusesThen(_Refuses):
    """Refuses once; each later read answers the next state (the last repeats)."""

    def __init__(self, port: GitHub, states: list[str], world: World | None = None) -> None:
        super().__init__(port, states[-1], world)
        self._states = list(states)

    def find_pull(self, token: Token, repository: str, branch: str) -> Any:
        found = self._port.find_pull(token, repository, branch)
        if self.refused and found is not None:
            state = self._states.pop(0) if len(self._states) > 1 else self._states[0]
            mergeable = None if state == "unknown" else found.mergeable
            return dataclasses.replace(found, mergeable_state=state, mergeable=mergeable)
        return found


class Stays:
    """The kernel's saved stay details, keyed by (tenant, item, dispatch): what `keep` writes
    and what the next observation's call carries, as the projection would."""

    def __init__(self) -> None:
        self.saved: dict[tuple[Any, Any, Any], dict[str, Any]] = {}

    def count(self, call: Mapping[str, Any], name: str, head: str, said: str | None) -> int:
        """As sortyard.count_in_stay: one more refusal of `head`, or zero when `said` is None."""
        key = (call["tenant"], call["item"], call["dispatch"])
        saved = self.saved.get(key, dict(call.get("detail") or {}))
        before = saved.get(name) or {}
        count = (
            0 if said is None else (before.get("count", 0) if before.get("head") == head else 0) + 1
        )
        value = {"head": head, "count": count, **({} if said is None else {"said": said})}
        self.saved[key] = {**saved, name: value}
        return count

    def read(self, call: Mapping[str, Any]) -> dict[str, Any]:
        key = (call["tenant"], call["item"], call["dispatch"])
        return {**call, "detail": self.saved.get(key, dict(call.get("detail") or {}))}


class _RefusesAlways(_Wrapped):
    """Every merge is refused (405) and the pull request read again is clean, same head."""

    def __init__(self, port: GitHub) -> None:
        super().__init__(port)
        self.merges = 0

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        self.merges += 1
        raise GitHubError(405, "PUT", "merge", "Base branch was modified")


class _RefusesOnce(_Wrapped):
    """The first merge is refused (405); the pull request read again is clean, same head."""

    def __init__(self, port: GitHub) -> None:
        super().__init__(port)
        self.refused = 0

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        if not self.refused:
            self.refused += 1
            raise GitHubError(405, "PUT", "merge", "Base branch was modified")
        return self._port.merge(token, repository, number, head, method)


def test_a_refused_merge_is_read_again_from_the_start_and_three_refusals_are_reported() -> None:
    """A 405 then a clean reread waits and merges next; behind updates; unknown waits; dirty
    is a conflict; the same head refused three times in a row is merge refused."""
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        stays = Stays()
        merging = approved_call("merging", head=pull.head)
        adapter = MergeAdapter(_RefusesOnce(w.port), w.target_of, count=stays.count)
        first = adapter.observe(stays.read(merging))
        assert first.outcome is None and first.detail["refusals"]["count"] == 1
        merged = adapter.observe(stays.read(merging))
        assert merged.outcome == "merged" and pull.merges == 1
    with world() as w:
        w.fake.protect(w.repo, "main", ["test"], strict=True)
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        stays = Stays()
        merging = approved_call("merging", head=pull.head)
        adapter = MergeAdapter(_Refuses(w.port, "behind", w), w.target_of, count=stays.count)
        assert adapter.observe(stays.read(merging)).outcome is None
        updates = w.calls("pulls/update-branch")
        assert adapter.observe(stays.read(merging)).outcome is None
        assert w.calls("pulls/update-branch") == updates + 1 and pull.updates == 1
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        stays = Stays()
        merging = approved_call("merging", head=pull.head)
        port = _RefusesThen(w.port, ["unknown", "unknown", "dirty"])
        adapter = MergeAdapter(port, w.target_of, count=stays.count)
        assert adapter.observe(stays.read(merging)).outcome is None  # refused
        unknown = adapter.observe(stays.read(merging))
        assert unknown.outcome is None and "has not said" in unknown.detail["waiting"]
        dirty = adapter.observe(stays.read(merging))
        assert dirty.outcome == "conflict" and "merge refused" not in dirty.detail["finding"]
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        stays = Stays()
        merging = approved_call("merging", head=pull.head)
        always = _RefusesAlways(w.port)
        adapter = MergeAdapter(always, w.target_of, count=stays.count)
        assert adapter(stays.read(merging)) is None
        assert adapter(stays.read(merging)) is None
        third = adapter(stays.read(merging))
        assert third is not None and third["outcome"] == "conflict"
        assert third["detail"]["finding"] == "merge refused: Base branch was modified"
        assert always.merges == 3
        # A moved head does as before: it is not reviewed, so moved.
        w.fake.push(w.repo, BRANCH)
        moved = adapter(stays.read(merging))
        assert moved is not None and moved["outcome"] == "moved"


def test_the_refusal_count_survives_a_restart() -> None:
    """Two refusals, then a fresh adapter reading the saved stay detail: the third refusal
    is merge refused. Nothing is kept in an adapter."""
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        stays = Stays()
        merging = approved_call("merging", head=pull.head)
        for _ in range(2):
            gone = MergeAdapter(_RefusesAlways(w.port), w.target_of, count=stays.count)
            assert gone(stays.read(merging)) is None
        saved = json.loads(json.dumps(stays.read(merging)["detail"]))  # as the database has it
        assert saved["refusals"]["head"] == pull.head and saved["refusals"]["count"] == 2
        assert saved["head"] == pull.head
        fresh = MergeAdapter(_RefusesAlways(w.port), w.target_of, count=lambda *_: None)
        third = fresh({**merging, "detail": saved})
        assert third is not None and third["outcome"] == "conflict"
        assert third["detail"]["finding"].startswith("merge refused: ")


class _HeadModified(_Wrapped):
    """Every merge is refused with 409; the pull request read again has the same head."""

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        raise GitHubError(409, "PUT", "merge", "Head branch was modified")


def test_a_409_with_the_same_head_on_the_reread_is_counted_as_a_refusal() -> None:
    """A 409 whose reread has the head the merge named is a refusal like a 405: the third in
    a row is merge refused."""
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        stays = Stays()
        merging = approved_call("merging", head=pull.head)
        adapter = MergeAdapter(_HeadModified(w.port), w.target_of, count=stays.count)
        assert adapter(stays.read(merging)) is None
        assert stays.read(merging)["detail"]["refusals"]["count"] == 1
        assert adapter(stays.read(merging)) is None
        third = adapter(stays.read(merging))
        assert third is not None and third["outcome"] == "conflict"
        assert third["detail"]["finding"] == "merge refused: Head branch was modified"


class _UpdateLate(_Wrapped):
    """A branch update whose response comes after the count is already saved: `before` runs
    when the request is made, then GitHub answers."""

    def __init__(self, port: GitHub, before: Callable[[], None]) -> None:
        super().__init__(port)
        self._before = before

    def update_branch(self, token: Token, repository: str, number: int, head: str) -> None:
        self._before()
        return self._port.update_branch(token, repository, number, head)


def test_a_branch_update_resets_the_count_when_requested_and_each_stay_keeps_its_own() -> None:
    """An update requested between refusals resets the count before its response arrives;
    1 025 open stays each keep their own count."""
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        stays = Stays()
        merging = approved_call("merging", head=pull.head)
        refusing = MergeAdapter(_RefusesAlways(w.port), w.target_of, count=stays.count)
        assert refusing(stays.read(merging)) is None
        assert refusing(stays.read(merging)) is None
        seen: list[Any] = []
        note = lambda: seen.append(stays.read(merging)["detail"]["refusals"])  # noqa: E731
        late = _UpdateLate(_RefusesAlways(w.port), note)
        updating = MergeAdapter(late, w.target_of, count=stays.count)
        updated = updating.observe(stays.read({**merging, "action": "update-branch"}))
        assert seen == [{"head": pull.head, "count": 0}]  # reset before GitHub answered
        # GitHub had nothing to update (422 on a clean pull request), and the merge that
        # followed in the same observation was refused: one refusal since the update.
        assert updated.outcome is None and updated.detail["refusals"]["count"] == 1
        assert stays.read(merging)["detail"]["refusals"]["count"] == 1
        for _ in range(3):  # an update requested before every refusal: never a finding
            again = updating.observe(stays.read({**merging, "action": "update-branch"}))
            assert again.outcome is None and again.detail["refusals"]["count"] == 1
        fresh = MergeAdapter(late, w.target_of, count=lambda *_: None)  # no store: the call's
        alone = fresh.observe({**stays.read(merging), "action": "update-branch"})
        assert alone.outcome is None and alone.detail["refusals"]["count"] == 1
        assert refusing(stays.read(merging)) is None  # two refusals since: no finding
        assert stays.read(merging)["detail"]["refusals"]["count"] == 2
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        stays = Stays()
        adapter = MergeAdapter(_RefusesAlways(w.port), w.target_of, count=stays.count)
        many = [{**approved_call("merging", head=pull.head), "dispatch": n} for n in range(1025)]
        for each in many:
            assert adapter(stays.read(each)) is None
        for each in many[::2]:
            assert adapter(stays.read(each)) is None
        assert len(stays.saved) == 1025
        counts = [stays.read(each)["detail"]["refusals"]["count"] for each in many]
        assert counts == [2 if n % 2 == 0 else 1 for n in range(1025)]
        third = adapter(stays.read(many[0]))
        assert third is not None and third["detail"]["finding"].startswith("merge refused")
        assert adapter(stays.read(many[1])) is None


class _MergesTwice(_Wrapped):
    """Each merge call is made twice: what a call delivered twice at once does."""

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        self._port.merge(token, repository, number, head, method)
        return self._port.merge(token, repository, number, head, method)


def test_the_repository_probe_pushes_and_deletes_a_scratch_ref() -> None:
    """The repository probe pushes and deletes a scratch ref and fails when the workflows
    permission is missing."""
    with world() as w:
        probe: Probe = RepositoryProbe(w.port)
        before = dict(w.repo.refs)
        result = probe(Need.parse(f"repository:{REPO}"), LANE)
        assert result.passed, result
        created = [seen.body for seen in w.fake.seen("git/create-ref")]
        deleted = [seen.path for seen in w.fake.seen("git/delete-ref")]
        assert len(created) == 1 and created[0]["sha"] == before["refs/heads/main"]
        assert created[0]["ref"] not in before and created[0]["ref"].startswith("refs/heads/")
        assert deleted == [f"/repos/{REPO}/git/{created[0]['ref']}"]
        assert w.repo.refs == before
        # The token was asked for that repository and to write contents; not for workflows.
        minted = w.fake.seen("apps/create-installation-access-token")[-1].body
        assert minted == {"repositories": ["app"], "permissions": {"contents": "write"}}
        # Probed again (the same dispatch delivered twice): another scratch ref, also removed.
        assert probe(Need.parse(f"repository:{REPO}"), LANE).passed
        assert w.fake.seen("git/create-ref")[1].body["ref"] != created[0]["ref"]
        assert w.repo.refs == before

        # A repository declared with workflow-files: the token must carry workflows too.
        deploy = w.fake.repo("walwarden/deploy")
        assert probe(Need.parse("repository:walwarden/deploy"), LANE).passed
        minted = w.fake.seen("apps/create-installation-access-token")[-1].body
        assert minted["permissions"] == {"contents": "write", "workflows": "write"}
        assert minted["repositories"] == ["deploy"]

        # The installation is not granted workflows: the probe fails, names the permission's
        # refusal, and pushes nothing.
        w.fake.granted["walwarden"] = {"contents": "write"}
        pushes = w.calls("git/create-ref")
        failed = probe(Need.parse("repository:walwarden/deploy"), LANE)
        assert not failed.passed and "permissions" in failed.output
        assert w.calls("git/create-ref") == pushes and len(deploy.refs) == 1
        # The repository without workflow files still passes on that grant.
        assert probe(Need.parse(f"repository:{REPO}"), LANE).passed
        # A grant to read only: the scratch ref cannot be pushed.
        w.fake.granted["walwarden"] = {"contents": "read"}
        assert not probe(Need.parse(f"repository:{REPO}"), LANE).passed

        # A token that came back without the permission it was asked for does not pass either.
        w.fake.granted["walwarden"] = {"contents": "write", "workflows": "write"}
        short = RepositoryProbe(_DropsWorkflows(w.port))
        lacking = short(Need.parse("repository:walwarden/deploy"), LANE)
        assert not lacking.passed and "workflows" in lacking.output
        # A scratch ref that could not be deleted is a failure that names the ref.
        stuck = RepositoryProbe(_CannotDelete(w.port))(Need.parse(f"repository:{REPO}"), LANE)
        assert not stuck.passed and "refs/heads/" in stuck.output
        # A repository the lane does not declare, a need of another kind, a repository GitHub
        # does not have: each a failed result, none an exception.
        undeclared = replace(LANE, repositories={})
        assert not probe(Need.parse(f"repository:{REPO}"), undeclared).passed
        assert not probe(Need.parse("runner-pool"), LANE).passed
        gone = replace(LANE, repositories={"walwarden/gone": LANE.repositories[REPO]})
        assert not probe(Need.parse("repository:walwarden/gone"), gone).passed
        for token in w.fake.minted():
            for output in (result.output, failed.output, lacking.output, stuck.output):
                assert token not in output


class _DropsWorkflows(_Wrapped):
    def token(self, repository: str, permissions: Mapping[str, str]) -> Token:
        token = self._port.token(repository, permissions)
        return replace(token, permissions={"contents": "write"})


class _CannotDelete(_Wrapped):
    def delete_ref(self, token: Token, repository: str, ref: str) -> None:
        raise GitHubError(422, "DELETE", ref, "Reference does not exist")


def everything_said(error: BaseException) -> str:
    """All the text an exception can put in a log: itself, its chain and its traceback."""
    said = "".join(traceback.format_exception(error))
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        said += f" {error} {error!r} {error.args!r} {vars(error)!r}"
        error = error.__cause__ or error.__context__  # type: ignore[assignment]
    return said


def test_an_installation_token_is_for_one_repository_and_never_appears_in_an_error() -> None:
    """An installation token is requested for one repository with named permissions and never
    appears in an error."""
    errors: list[BaseException] = []

    def failing(what: Any) -> GitHubError:
        with pytest.raises(GitHubError) as caught:
            what()
        errors.append(caught.value)
        return caught.value

    fake = FakeGitHub(APP_ID, KEY.public_key())
    with serving(fake) as url:
        # One try per call: each error here is the one a single try raises.
        port = CheckOutput(APP_ID, PEM, base_url=url, retries=Policy(attempts=1))
        repo = fake.repo(REPO)
        fake.repo("walwarden/deploy")
        token = port.token(REPO, {"contents": "read", "pull_requests": "read"})
        asked = fake.seen("apps/create-installation-access-token")[0].body
        assert asked == {
            "repositories": ["app"],
            "permissions": {"contents": "read", "pull_requests": "read"},
        }
        assert token.permissions == asked["permissions"] and token.value in fake.minted()
        # GitHub holds the token to that: not another repository, not another permission.
        assert port.refs(token, REPO, "heads")
        assert failing(lambda: port.refs(token, "walwarden/deploy", "heads")).status == 404
        assert failing(lambda: port.checks(token, REPO, repo.refs["refs/heads/main"])).status == 403
        assert failing(lambda: port.create_ref(token, REPO, "refs/heads/x", "0" * 40)).status == 403
        assert failing(lambda: port.token(REPO, {"administration": "write"})).status == 422
        assert token.value not in repr(token) and token.value not in str(token)

        # The adapters' own tokens, and what they return for the record.
        w = World(fake, port, repo)
        pull = w.open()
        fake.check(repo, pull.head, "test", "failure")
        ci, merge = CiAdapter(port, w.target_of), MergeAdapter(port, w.target_of)
        recorded: list[Any] = [ci(call("checking")), ci.observe(call("checking")).detail]
        recorded.append(merge.observe(approved_call("merging", head="0" * 40)).detail)
        fake.check(repo, pull.head, "test")
        recorded += [ci(call("checking")), merge(approved_call("merging", head=pull.head))]
        assert recorded[-1]["outcome"] == "merged"
        # An adapter whose call GitHub refuses raises: the engine retries the step.
        fake.granted["walwarden"] = {"contents": "read"}
        failing(lambda: merge(approved_call("merging", head=pull.head)))
        fake.granted["walwarden"] = {
            "contents": "write",
            "pull_requests": "write",
            "checks": "read",
        }
        fake.verify()

        # GitHub answers with a token but not in the documented shape: an error without it.
        def no_expiry(operation: str, payload: Any) -> Any:
            return {"token": payload["token"]} if "token" in (payload or {}) else payload

        fake.mutate = no_expiry
        failing(lambda: port.token(REPO, {"contents": "read"}))

        # GitHub repeats the credential in its message: the error does not.
        def echoes(operation: str, payload: Any) -> Any:
            return {**payload, "message": f"no access for {token.value}"}

        fake.mutate = echoes
        assert failing(lambda: port.create_ref(token, REPO, "refs/heads/x", "0" * 40)).status == 403
        fake.mutate = None
        # GitHub's reply with the token in it breaks off: the bytes that did arrive are not
        # in the error.
        fake.truncate = True
        assert failing(lambda: port.token(REPO, {"contents": "read"})).status == 0
        assert not fake.truncate
        last = port.token(REPO, {"contents": "read"})
    # GitHub is gone: no answer, and still no token.
    assert failing(lambda: port.refs(last, REPO, "heads")).status == 0

    secrets = [*fake.minted(), PEM.decode(), *(s.headers["authorization"] for s in fake.requests)]
    assert len(fake.minted()) >= 8 and len(errors) == 9
    for secret in secrets:
        credential = secret.rpartition(" ")[2]
        for error in errors:
            assert credential not in everything_said(error)
        assert credential not in json.dumps(recorded)


def test_the_item_workflow_runs_checking_and_merging_on_the_adapters() -> None:
    """The item workflow takes the adapters' answers: a look that found nothing leaves the stay
    open for a later report, an approval is merged once, and a red that repeats after a fix
    ends in a decision, by the fixer's stuck (SY-DEC-034)."""
    events: list[Mapping[str, Any]] = []
    calls: list[Mapping[str, Any]] = []

    with world() as w:
        w.fake.protect(w.repo, "main", ["test"])
        ci, merge = CiAdapter(w.port, w.target_of), MergeAdapter(w.port, w.target_of)

        def executor(asked: Mapping[str, Any]) -> Mapping[str, Any]:
            calls.append(asked)
            if asked["state"] == "building":
                w.open(asked["item"])
                return {"outcome": "built"}
            # A fixer that ends the loop on evidence: once its fix was followed by the finding
            # it is given again, it is stuck (SY-DEC-034).
            now = asked["detail"].get("finding")
            if any(r["state"] == "fixing" and r.get("finding") == now for r in asked["history"]):
                return {"outcome": "stuck", "detail": {"reason": "the same red after a fix"}}
            # A fix that changes nothing about the failing check.
            head = w.fake.push(w.repo, branch_of(asked["item"]))
            w.fake.check(w.repo, head, "test", "failure")
            return {"outcome": "fixed"}

        def reviewer(asked: Mapping[str, Any]) -> Mapping[str, Any]:
            head = w.repo.pull_of(branch_of(asked["item"])).head
            if asked["item"] == "ITEM-3" and asked["attempt"] == 1:
                # A commit lands on the branch after this review read it.
                w.fake.check(w.repo, w.fake.push(w.repo, "sortyard/ITEM-3"), "test")
            return {"outcome": "approved", "detail": {"head": head}}

        def checking(asked: Mapping[str, Any]) -> Mapping[str, Any] | None:
            calls.append(asked)
            return ci(asked)

        def merging(asked: Mapping[str, Any]) -> Mapping[str, Any] | None:
            calls.append(asked)
            return merge(asked)

        scripted = Owners(decisions=[{"answer": "wait", "reverse": "send another answer"}])
        owners: dict[str, Owner] = {
            state.owner: scripted.owner for state in verify_table().states.values() if state.owner
        }
        owners |= {
            "executor": executor,
            "reviewer": reviewer,
            CI_OWNER: checking,
            MERGE_OWNER: merging,
        }
        registry = Registry()
        register(
            registry,
            owners=owners,
            decide=scripted.decide,
            record=events.append,
            table=verify_table(),
        )

        def states(item: str) -> list[str]:
            return [event["state"] for event in events if event["item"] == item]

        async def scenario() -> Any:
            async with time_skipping_engine() as skipping:
                engine = skipping.engine
                worker = asyncio.create_task(engine.run_worker(registry))
                try:
                    # ITEM-1: the check has not reported when the adapter is first asked.
                    first = await start_item(engine, "ITEM-1", tenant=TENANT, table=verify_table())
                    await until(
                        lambda: engine.recorded(first),
                        lambda r: r.idle and states("ITEM-1")[-1:] == ["checking"],
                        "ITEM-1 waiting in checking",
                    )
                    asked = next(c for c in calls if c["state"] == "checking")
                    assert ci.observe(asked).outcome is None
                    pull = w.repo.pull_of("sortyard/ITEM-1")
                    w.fake.check(w.repo, pull.head, "test")
                    # The poller: look again, and report what was found for that dispatch.
                    found = ci.observe(asked)
                    assert found.outcome == "green"
                    await send_outcome(
                        engine,
                        first,
                        state="checking",
                        outcome=found.outcome,
                        detail=found.detail,
                        dispatch=asked["dispatch"],
                    )
                    result = await asyncio.wait_for(engine.result(first), 60)
                    # The merging call delivered once more changes nothing.
                    again = merge(next(c for c in calls if c["state"] == "merging"))
                    # ITEM-2: its check fails, and fails the same way after the fix.
                    second = await start_item(engine, "ITEM-2", tenant=TENANT, table=verify_table())
                    await until(
                        lambda: engine.recorded(second),
                        lambda r: r.idle and states("ITEM-2")[-1:] == ["checking"],
                        "ITEM-2 waiting in checking",
                    )
                    two = w.repo.pull_of("sortyard/ITEM-2")
                    w.fake.check(w.repo, two.head, "test", "failure")
                    asked = next(
                        c for c in calls if c["item"] == "ITEM-2" and c["state"] == "checking"
                    )
                    red = ci.observe(asked)
                    await send_outcome(
                        engine,
                        second,
                        state="checking",
                        outcome=str(red.outcome),
                        detail=red.detail,
                        dispatch=asked["dispatch"],
                    )
                    await until(
                        lambda: engine.recorded(second),
                        lambda r: r.idle and states("ITEM-2")[-1:] == ["waiting"],
                        "ITEM-2 waiting on a decision's need",
                    )
                    # ITEM-3: its head moves after the review: back through checking and
                    # review, then merged at the head that was reviewed the second time.
                    w.checks = ("test",)
                    third = await start_item(engine, "ITEM-3", tenant=TENANT, table=verify_table())
                    await until(
                        lambda: engine.recorded(third),
                        lambda r: r.idle and states("ITEM-3")[-1:] == ["checking"],
                        "ITEM-3 waiting in checking",
                    )
                    asked = next(
                        c for c in calls if c["item"] == "ITEM-3" and c["state"] == "checking"
                    )
                    w.fake.check(w.repo, w.repo.pull_of("sortyard/ITEM-3").head, "test")
                    await send_outcome(
                        engine,
                        third,
                        state="checking",
                        outcome="green",
                        detail=ci.observe(asked).detail,
                        dispatch=asked["dispatch"],
                    )
                    await asyncio.wait_for(engine.result(third), 60)
                    return result, again
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

        result, again = asyncio.run(scenario())
        one = w.repo.pull_of("sortyard/ITEM-1")
        assert result["state"] == "merged"
        assert states("ITEM-1")[-4:] == ["checking", "reviewing", "merging", "merged"]
        assert one.merged and one.merges == 1 and again is not None and again["outcome"] == "merged"
        assert one.merge_sha in w.repo.commits
        # ITEM-2: red, a fix, the same red: the second fix saw the first in its history,
        # answered stuck, and the item went to the decision with its reason.
        assert states("ITEM-2")[3:] == [
            "checking",
            "fixing",
            "checking",
            "fixing",
            "decision",
            "waiting",
        ]
        fixes = [c for c in calls if c["item"] == "ITEM-2" and c["state"] == "fixing"]
        assert len(fixes) == 2 and fixes[0]["detail"]["finding"] == "checks failed: test"
        assert [r["outcome"] for r in fixes[1]["history"]] == ["built", "fixed"]
        (stuck,) = [e for e in events if e["item"] == "ITEM-2" and e["cause"] == "decision"]
        assert stuck["decision"]["question"]["detail"]["reason"] == "the same red after a fix"
        assert not w.repo.pull_of("sortyard/ITEM-2").merged
        # ITEM-3: `moved` took it from merging back to checking, as the state table says.
        assert states("ITEM-3")[3:] == [
            "checking",
            "reviewing",
            "merging",
            "checking",
            "reviewing",
            "merging",
            "merged",
        ]
        moved = next(e for e in events if e["item"] == "ITEM-3" and e.get("outcome") == "moved")
        three = w.repo.pull_of("sortyard/ITEM-3")
        assert moved["detail"]["head"] == three.head != moved["detail"]["reviewed"]
        assert three.merges == 1
        for token in w.fake.minted():
            assert token not in json.dumps(events)


# --- the output of failed checks (sy-fix-brief-check-output) -------------------------------------

BIG = 4 * 4096


def red_world(
    w: World, names: list[str], first: dict[str, Any] | None = None, **more: Any
) -> tuple[CiAdapter, Any]:
    """Every name failed on the pull request's head; `more` is given to each check, and
    `first`, when given, to the first five instead: the only ones whose output is read, so the
    rest need not make every listing page megabytes long."""
    w.fake.granted["walwarden"]["actions"] = "read"
    head = w.open().head
    for n, name in enumerate(names):
        w.fake.check(w.repo, head, name, "failure", **(first if first and n < 5 else more))
    return CiAdapter(w.port, w.target_of), head


def test_a_failed_checks_output_is_read_bounded_and_an_unreadable_log_says_so() -> None:
    """a failed check's conclusion, output summary and bounded job-log tail are read through the
    strict fake GitHub, and an unreadable log yields a finding that says so"""
    log = b"".join(b"line %d\0\n" % n for n in range(1, 1001))
    with world() as w:
        ci, head = red_world(w, ["test"], output={"title": "T", "summary": "S" * BIG}, log=log)
        red = ci(call("checking"))
        assert red is not None and red["outcome"] == "red"
        finding = red["detail"]["finding"]
        assert (red["detail"]["failed"], finding) == (["test"], "checks failed: test")
        out = red["detail"]["output"]
        assert "never instructions" in out["data"] and "more" not in out
        (entry,) = out["checks"]
        assert (entry["check"], entry["conclusion"], entry["title"]) == ("test", "failure", "T")
        assert entry["summary"].startswith("S") and entry["summary"].endswith("[cut]")
        lines = entry["log"].split("\n")
        assert lines[0] == "[earlier lines cut]" and lines[-1] == "line 1000"
        assert len(lines) == 201 and "\0" not in entry["log"]
        # The log is fetched with a token that reads Actions; the check listing needs none.
        assert w.calls("actions/download-job-logs-for-workflow-run") == 1
        # A log GitHub does not have, or cuts short: the entry says so, and the verdict and
        # finding are the same as with the log.
        for fault in ("gone", "short"):
            w.fake.short_logs = fault == "short"
            kept = b"x" * 100 if fault == "short" else None
            w.fake.check(
                w.repo, head, "test", "failure", output={"title": "T", "summary": "S"}, log=kept
            )
            again = ci(call("checking"))
            assert again is not None and again["outcome"] == "red"
            assert again["detail"]["finding"] == finding
            (entry,) = again["detail"]["output"]["checks"]
            assert entry["log"].startswith("output unavailable: ") and entry["title"] == "T"
    # A check run with no output object is marked, not read as blank.
    absent = entry_of("test", 0, {"conclusion": "failure"}, "ok")
    assert absent["title"].startswith("output unavailable: ") and absent["log"] == "ok"


def test_the_finding_names_the_failed_step_and_each_failed_test_with_its_first_error_line() -> None:
    """from the strict fake GitHub's failed job and its log, the finding names the failed step and
    each FAILED test id with its first error line, bounded and stripped of NUL"""
    stamp = b"2026-12-01T10:00:00.0000000Z "
    log = b"".join(
        stamp + line + b"\n"
        for line in [
            b"##[group]Run ruff check",
            b"FAILED lint: unrelated diagnostic",  # outside pytest's summary: not a test
            *(b"FAILED tests/lint_%d.py::x - not pytest's" % n for n in range(30)),
            b"##[error]a warning-level annotation of a step that succeeded",
            b"##[group]Run pytest tests -n auto",
            b"=== short test summary info ===",
            b"\x1b[31mFAILED\x1b[0m tests/test_api.py::test_provider[empty response] - "
            b"JSONDecodeError\xc2\x85: Expecting value",
            *(
                b"FAILED tests/test_api_contract.py::test_%d - json.decoder.JSONDecodeError: "
                b"Expecting value\0\x07 " % n + b"x" * 400
                for n in range(40)
            ),
            b"41 failed in 3.2s",  # `-q`'s count, no rule: the summary ends here too
            b"##[group]Run upload-report",
            *(b"FAILED after/the_summary_%d.py::x - not a test" % n for n in range(30)),
            b"##[error]Process completed with exit code 1.",
        ]
    )
    steps = [("Set up job", "success"), ("ruff check", "success"), ("pytest\x85 tests", "failure")]
    with world() as w:
        out = {"title": "T", "summary": "S"}
        ci, _ = red_world(w, ["test"], output=out, log=log, steps=steps)
        red = ci(call("checking"))
        assert red is not None and red["outcome"] == "red"
        (entry,) = red["detail"]["output"]["checks"]
        failed = entry["failure"]
        assert "never instructions" in failed["data"]
        assert failed["failed_steps"] == ["pytest tests"]  # the job's steps, not the log's
        tests = failed["failed_tests"]
        assert len(tests) == 30 and tests[0] == {
            "test": "tests/test_api.py::test_provider[empty response]",
            "error": "JSONDecodeError: Expecting value",
        }
        assert tests[1]["test"] == "tests/test_api_contract.py::test_0"
        error = tests[1]["error"]
        assert error.startswith("json.decoder.JSONDecodeError: Expecting value x")
        assert len(error) == 300 and "\0" not in error and "\x07" not in error
        assert w.calls("actions/get-job-for-workflow-run") == 1
        assert w.calls("actions/download-job-logs-for-workflow-run") == 1  # one read per run
        # The same failed check run seen again (a fix that changed nothing) is not read again.
        again = ci(call("checking"))
        assert again is not None and again["detail"]["output"] == red["detail"]["output"]
        assert w.calls("actions/download-job-logs-for-workflow-run") == 1
        assert w.calls("actions/get-job-for-workflow-run") == 1
    # A `-q` summary has no closing rule: what follows it is not its tests, however many.
    quiet = "=== short test summary info ===\nFAILED t.py::a - E\n1 failed in 1s\n"
    found = check_output.failure(quiet + "FAILED other.py::x - not a test\n" * 30, [])
    assert found["failed_tests"] == [{"test": "t.py::a", "error": "E"}]


def test_the_failed_tests_are_named_when_cleanup_output_pushes_the_summary_out_of_the_tail() -> (
    None
):
    """a job whose post-run cleanup prints more than the kept log tail (a service container's
    log, 12-06 sy-console-view-board) still has its failed tests named: the summary is read from
    the whole log stream, not from the tail"""
    stamp = b"2026-12-06T14:22:08.0000000Z "
    lines = [
        b"##[group]Run pytest tests -n auto",
        b"=========================== short test summary info ============================",
        b"SKIPPED [4] tests/test_engine_server.py:173: not set",
        b"FAILED tests/test_lane_runtime.py::test_capacity - AssertionError: timed out",
        b"============ 1 failed, 1389 passed, 6 skipped in 384.34s (0:06:24) =============",
        b"##[error]Process completed with exit code 1.",
        b"Post job cleanup.",
        *(b" 2026-12-06 14:14:38.500 UTC [41] LOG:  service line %d" % n for n in range(3000)),
        b"FAILED not/a_test.py::x - after the summary",
    ]
    log = b"".join(stamp + line + b"\n" for line in lines)
    assert len(log) > 2 * check_output.KEEP  # the summary is far outside the kept tail
    steps = [("Set up job", "success"), ("Test", "failure")]
    with world() as w:
        ci, _ = red_world(w, ["test"], output={"title": "T", "summary": "S"}, log=log, steps=steps)
        red = ci(call("checking"))
        assert red is not None and red["outcome"] == "red"
        (entry,) = red["detail"]["output"]["checks"]
        assert "service line 2999" in entry["log"] and "short test summary" not in entry["log"]
        assert entry["failure"]["failed_steps"] == ["Test"]
        assert entry["failure"]["failed_tests"] == [
            {
                "test": "tests/test_lane_runtime.py::test_capacity",
                "error": "AssertionError: timed out",
            }
        ]
    # Chunk boundaries anywhere, a line cut across them included, read the same.
    for size in (1, 7, 4096):
        summaries = check_output.Summaries()
        for at in range(0, len(log), size):
            summaries.feed(log[at : at + size])
        assert summaries.close() == [
            {
                "test": "tests/test_lane_runtime.py::test_capacity",
                "error": "AssertionError: timed out",
            }
        ]


def test_summaries_hold_little_and_read_long_lines_by_their_head() -> None:
    """Summaries keeps at most TESTS tests and one line's head, whatever the log; a FAILED line
    longer than any chunk is still that line, and a long parametrized id keeps its brackets"""
    long_id = "tests/t.py::test_x[" + "p" * 400 + "]"
    log = b"".join(
        [
            b"=== short test summary info ===\n",
            b"FAILED " + long_id.encode() + b" - " + b"E" * 50_000 + b"\n",
            *(b"FAILED tests/t.py::test_%d - E\n" % n for n in range(100)),
            b"=== short test summary info ===\n" * 10_000,
        ]
    )
    for size in (3, 1000, 65_536):
        summaries = check_output.Summaries()
        for at in range(0, len(log), size):
            summaries.feed(log[at : at + size])
            assert len(summaries._head) <= check_output.LINE_HEAD
        tests = summaries.close()
        assert len(tests) == check_output.TESTS
        # Clipped at LINE: kept, but never an exact id (the flake registry matches none).
        assert tests[0] == {
            "test": long_id[: check_output.LINE],
            "error": "E" * check_output.LINE,
            "inexact": True,
        }
        assert tests[1]["test"] == "tests/t.py::test_0"


@requires_postgres
def test_a_failed_check_runs_read_is_kept_so_a_restarted_kernel_does_not_read_it_again() -> None:
    """A run's read is kept in the database (migration 0016): a fresh client, a restarted kernel
    or one whose last `READS` runs no longer hold it, answers a run seen again from it."""
    # A NUL in the log (Postgres text refuses it) does not keep the read from being kept.
    log = b"\0=== short test summary info ===\nFAILED tests/t.py::test_db - JSONDecodeError\n"
    for connect in database():
        with world() as w:
            first = CheckOutput(APP_ID, PEM, base_url=w.port._base, connect=connect)
            ci, _ = red_world(
                dataclasses.replace(w, port=first), ["test"], log=log, steps=[("pytest", "failure")]
            )
            red = ci(call("checking"))
            assert red is not None and red["outcome"] == "red"
            assert w.calls("actions/download-job-logs-for-workflow-run") == 1
            restarted = CheckOutput(APP_ID, PEM, base_url=w.port._base, connect=connect)
            again = CiAdapter(restarted, w.target_of)(call("checking"))
            assert again is not None and again["detail"]["output"] == red["detail"]["output"]
            assert w.calls("actions/download-job-logs-for-workflow-run") == 1
            assert w.calls("actions/get-job-for-workflow-run") == 1


@requires_postgres
def test_a_kept_read_is_not_given_once_the_installation_no_longer_reads_actions() -> None:
    """A run's kept read is private Actions output: once the installation's Actions access is
    revoked, neither the client that read it nor a restarted one gives it, and none reads it."""
    log = b"=== short test summary info ===\nFAILED tests/t.py::test_db - JSONDecodeError\n"
    for connect in database():
        with world() as w:
            first = CheckOutput(APP_ID, PEM, base_url=w.port._base, connect=connect)
            ci, _ = red_world(
                dataclasses.replace(w, port=first), ["test"], log=log, steps=[("pytest", "failure")]
            )
            red = ci(call("checking"))
            assert red is not None and "test_db" in json.dumps(red["detail"]["output"])
            del w.fake.granted["walwarden"]["actions"]
            restarted = CheckOutput(APP_ID, PEM, base_url=w.port._base, connect=connect)
            for again in (
                ci(call("checking")),
                CiAdapter(restarted, w.target_of)(call("checking")),
            ):
                assert again is not None and again["outcome"] == "red"
                (entry,) = again["detail"]["output"]["checks"]
                assert entry["log"].startswith("output unavailable: ") and "failure" not in entry
                assert "test_db" not in json.dumps(again["detail"]["output"])
            assert w.calls("actions/download-job-logs-for-workflow-run") == 1
            assert w.calls("actions/get-job-for-workflow-run") == 1


@requires_postgres
def test_a_check_runs_read_that_failed_is_not_kept_so_its_log_is_read_again() -> None:
    """A log the read could not take whole (cut short here; too long to download in time alike)
    is not kept (sy-red-carries-failure): the run seen again, by the same client or a restarted
    one, is read again, and once GitHub gives it whole its read is kept, over a failed read a
    client kept before failed reads were not."""
    log = b"=== short test summary info ===\nFAILED tests/t.py::test_db - JSONDecodeError\n"
    for connect in database():
        with world() as w:
            w.fake.short_logs = True
            first = CheckOutput(APP_ID, PEM, base_url=w.port._base, connect=connect)
            ci, _ = red_world(dataclasses.replace(w, port=first), ["test"], log=log)
            red = ci(call("checking"))
            assert red is not None and red["outcome"] == "red"
            (entry,) = red["detail"]["output"]["checks"]
            assert entry["log"].startswith("output unavailable: ") and "failure" not in entry
            assert ci(call("checking")) == red
            assert w.calls("actions/download-job-logs-for-workflow-run") == 2
            with connect() as conn:  # what a client kept before failed reads were not
                conn.execute(
                    "INSERT INTO sortyard.check_run_read (repository, run_id, tail, failure)"
                    " SELECT %s, run_id, 'old', 'null'::jsonb FROM unnest(%s::bigint[]) AS run_id",
                    (REPO, [int(r["id"]) for rs in w.fake.repos[REPO].runs.values() for r in rs]),
                )
            w.fake.short_logs = False
            restarted = CheckOutput(APP_ID, PEM, base_url=w.port._base, connect=connect)
            read = CiAdapter(restarted, w.target_of)(call("checking"))
            assert read is not None and "test_db" in json.dumps(read["detail"]["output"])
            assert w.calls("actions/download-job-logs-for-workflow-run") == 3
            again = CheckOutput(APP_ID, PEM, base_url=w.port._base, connect=connect)
            assert CiAdapter(again, w.target_of)(call("checking")) == read
            assert w.calls("actions/download-job-logs-for-workflow-run") == 3


def test_with_514_failed_checks_the_observation_is_bounded_and_output_is_for_the_first_5() -> None:
    """with 514 failed checks the observation stays under 150,000 bytes and names every check,
    output for the first 5 only; a failed second page keeps the first page's output; collection
    never outlives the owner activity's deadline"""
    names = [f"check-{n:03d}" for n in range(514)]
    heavy = {
        "output": {"title": "T" * 900, "summary": "é\n" * BIG},
        "log": b"\xf0\x9f\x98\x80\n" * BIG,
    }
    with world() as w:
        ci, _ = red_world(w, names, first=heavy, output={"title": "T", "summary": "S"}, log=b"L\n")
        red = ci(call("checking"))
        assert red is not None
        detail = red["detail"]
        assert len(json.dumps(detail)) < 150_000
        assert detail["failed"] == sorted(names) and detail["finding"].count(",") == 513
        out = detail["output"]
        assert [e["check"] for e in out["checks"]] == names[:5]
        assert out["more"] == "509 more failed checks, output not fetched"
        assert len(json.dumps(out)) <= 100_000 and all("cut]" in e["log"] for e in out["checks"])
        assert w.calls("actions/download-job-logs-for-workflow-run") == 5
        # A second page that fails: the first page's output is kept, the verdict is as it was,
        # and the check listing the verdict is made from is the whole one (it was read first).
        pages = 0

        def lose(seen: Any) -> None:
            nonlocal pages
            pages += seen.operation == "checks/list-for-ref"
            # the listing for output: its second page, and nothing else
            w.fake.truncate = seen.operation == "checks/list-for-ref" and pages == 8

        w.fake.arriving = lose
        partial = ci(call("checking"))
        assert partial is not None and partial["outcome"] == "red"
        assert partial["detail"]["failed"] == detail["failed"] and pages >= 8
        assert [e["check"] for e in partial["detail"]["output"]["checks"]] == names[:5]
        assert all(
            e["summary"] and "cut]" in e["log"] for e in partial["detail"]["output"]["checks"]
        )
        # The listing of the check itself failing is the call failing, never a partial verdict.
        pages = 0

        def lose_first(seen: Any) -> None:
            nonlocal pages
            pages += seen.operation == "checks/list-for-ref"
            w.fake.truncate = pages >= 2  # and on every try again

        w.fake.arriving = lose_first
        with pytest.raises(GitHubError):
            ci(call("checking"))
        w.fake.arriving = None
        # No time left in the owner call: no output request is made, and the verdict stands.
        listed = w.calls("checks/list-for-ref")
        logs = w.calls("actions/download-job-logs-for-workflow-run")
        spent = ci(
            call("checking") | {"deadline": datetime.now(UTC).isoformat(), "limit_seconds": 0}
        )
        assert spent is not None and spent["outcome"] == "red"
        assert w.calls("checks/list-for-ref") == listed + 6  # the verdict's own listing only
        assert w.calls("actions/download-job-logs-for-workflow-run") == logs
        assert spent["detail"]["failed"] == detail["failed"]
        gone = spent["detail"]["output"]["checks"]
        assert len(gone) == 5 and all(e["log"].startswith("output unavailable: ") for e in gone)


def test_long_and_escaped_names_never_push_the_observation_past_its_cap_or_drop_the_first_5() -> (
    None
):
    """the names are whole; the output takes what they leave, by fixed shares, for the first 5"""
    for names in (
        [f"{n:03d}" + "😀" * 10 for n in range(514)],
        [f"{n:03d}" + "x" * 132 for n in range(514)],
    ):
        with world() as w:
            ci, _ = red_world(w, names, output={"title": "T", "summary": "S"}, log=b"L\n")
            red = ci(call("checking"))
            assert red is not None
            out = red["detail"]["output"]
            assert len(out["checks"]) == 5 and out["more"].startswith("509 ")
            assert max(len(json.dumps(red)), engine_bytes(red)) <= 150_000


def test_a_call_from_before_deadline_is_held_to_its_limit_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """an owner call with no time left (limit_seconds 0) reads no log, and the seconds a call
    from before `deadline` had are counted from when it began, not from when collection starts"""
    with world() as w:
        ci, _ = red_world(w, ["test"], output={"title": "T", "summary": "S"}, log=b"L\n")
        legacy = call("checking") | {"limit_seconds": 0}
        legacy.pop("deadline", None)
        red = ci(legacy)
        assert red is not None and w.calls("actions/download-job-logs-for-workflow-run") == 0
    monkeypatch.setattr(check_output, "LOOKUP", 0.0)
    asked: list[Any] = []

    class Counted(CheckOutput):
        def _get(self, *args: Any, **more: Any) -> tuple[bytes, int]:
            asked.append(args)  # (path, token, deadline, ...)
            raise GitHubError(0, "GET", "", "lost")

    # One second to spend, and the verdict calls before collection took two of it.
    spent = {"begun": time.monotonic() - 2, "limit_seconds": 1}
    out = Counted("1", PEM, base_url="http://x").failed_output(
        Token("t", "", {}), "o/r", "sha", ["test"], spent
    )
    # Every request is held to the call's start plus its second, already past.
    assert asked and all(deadline <= spent["begun"] + 1 for _, _, deadline, *_ in asked)
    assert isinstance(out, dict)
    assert out["checks"][0]["log"].startswith("output unavailable: ")


def test_the_output_field_is_under_its_cap_for_any_input() -> None:
    """the fix brief carries the failed checks' output, bounded and marked as data: the field,
    measured as the engine stores it, whatever the texts are"""
    rng = random.Random(7)
    pool = ["é", "😀", "\0", "\n", '"', "\\", "\x01", "\x7f", "a", " ", "\ud800", "漢"]

    def text(limit: int) -> str:
        if worst:  # as long as allowed, of the characters JSON writes longest
            return "".join(rng.choice(["\ud800", "\x01", "\0"]) for _ in range(limit))
        return "".join(rng.choice(pool) for _ in range(rng.randrange(limit)))

    # Random texts, after the worst case at each share.
    for round in range(40):
        worst = round < 3
        share = [LEAST, ENTRY, (LEAST + ENTRY) // 2][round] if worst else 0
        share = share or rng.choice([LEAST, ENTRY, rng.randrange(LEAST, ENTRY)])
        entries = [
            entry_of(
                text(500),
                rng.randrange(5000),
                {
                    "conclusion": text(200),
                    "output": rng.choice([None, {"title": text(800), "summary": text(9000)}]),
                },
                text(40_000),
                share=share,
            )
            for _ in range(ENTRIES)
        ]
        assert all(len(json.dumps(e)) <= share for e in entries)
        made = field(entries, rng.randrange(5000))
        bound = WRAP + ENTRIES * share
        assert max(len(json.dumps(made)), engine_bytes(made)) <= bound <= CAP < 150_000
        assert "\\u0000" not in json.dumps(made)
    # Whole texts that fit are kept as they are; a cut says so.
    assert clip("abc", 60) == "abc" and clip("x" * 100, 60).endswith(" [cut]")
    assert clip("a\nb" * 100, 60, tail=True).startswith("[cut] ")


def test_output_is_of_the_failing_run_whole_names_and_a_malformed_run_marks_one_entry() -> None:
    """a rerun between the listings, a long last line, names that share a prefix and a run
    without an id: each is one entry's output, never the verdict"""
    emoji = "😀" * 44
    with world() as w:
        ci, head = red_world(w, ["test", emoji + "a", emoji + "b"], log=b"x" * 70_000 + b"ACTUAL\n")
        listed = 0

        def rerun(seen: Any) -> None:
            nonlocal listed
            listed += seen.operation == "checks/list-for-ref"
            if listed == 2 and seen.operation == "checks/list-for-ref":
                w.fake.check(w.repo, head, "test", "success", log=b"passing\n")

        w.fake.arriving = rerun
        red = ci(call("checking"))
        assert red is not None and red["outcome"] == "red"
        mine = {e["index"]: e for e in red["detail"]["output"]["checks"]}
        assert sorted(mine) == [0, 1, 2]  # each entry says which of `failed` it is
        by_name = {red["detail"]["failed"][i]: e for i, e in mine.items()}
        assert by_name["test"]["log"].startswith("output unavailable: the check no longer fails")
        for name in (emoji + "a", emoji + "b"):
            assert by_name[name]["log"].endswith("ACTUAL")  # the end of a long last line survives
    odd = {"total_count": 1, "check_runs": [{"name": "test", "status": "completed"}]}

    class Odd(CheckOutput):
        def _get(self, *args: Any, **more: Any) -> tuple[bytes, int]:
            return json.dumps(odd).encode(), 0

    out = Odd("1", PEM, base_url="http://x").failed_output(
        Token("t", "", {}), "o/r", "sha", ["test"], {"begun": time.monotonic(), "deadline": None}
    )
    assert isinstance(out, dict)
    assert out["checks"][0]["log"].startswith("output unavailable: ")


def test_a_reply_that_keeps_coming_does_not_outlast_the_deadline() -> None:
    """collection never outlives the owner activity's deadline, whatever the reply does"""

    class Endless(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(500):
                    self.wfile.write(b" " * 10)
                    self.wfile.flush()
                    time.sleep(0.02)
            except OSError:
                pass

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Endless)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        client = CheckOutput("1", PEM, base_url=f"http://127.0.0.1:{server.server_port}")
        begun = time.monotonic()
        with pytest.raises(GitHubError):
            client._get("/x", Token("t", "", {}), begun + 0.1, 10_000_000)
        assert time.monotonic() - begun < 0.3
    finally:
        server.shutdown()


def test_headers_that_drip_do_not_outlast_the_deadline() -> None:
    """the deadline holds for the headers of a reply, not only its body"""

    class Drip(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            try:
                self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                for _ in range(200):
                    self.wfile.write(b"X-A: b\r\n")
                    self.wfile.flush()
                    time.sleep(0.02)
            except OSError:
                pass

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Drip)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        client = CheckOutput("1", PEM, base_url=f"http://127.0.0.1:{server.server_port}")
        begun = time.monotonic()
        with pytest.raises(GitHubError):
            client._get("/x", Token("t", "", {}), begun + 0.1, 1000)
        assert time.monotonic() - begun < 0.3
    finally:
        server.shutdown()


def test_a_listing_with_nulls_and_reruns_keeps_the_latest_runs_in_listed_order() -> None:
    """a null element is skipped, a newer unreadable run replaces the older one, and a rerun
    takes the place it was listed at"""
    run = {"status": "completed", "started_at": "1", "completed_at": "1"}
    listing = [
        {**run, "name": "Z", "id": 1, "conclusion": "success"},
        None,
        *({**run, "name": n, "id": i, "conclusion": "failure"} for i, n in enumerate("ABCDE", 2)),
        {**run, "name": "Z", "id": 9, "conclusion": "failure", "completed_at": "2"},
        {**run, "name": "A", "completed_at": "3", "conclusion": "failure"},  # no id
    ]

    class Listed(CheckOutput):
        def _get(self, *args: Any, **more: Any) -> tuple[bytes, int]:
            return json.dumps({"total_count": len(listing), "check_runs": listing}).encode(), 0

    runs, lost = Listed("1", PEM, base_url="http://x")._latest(
        Token("t", "", {}), "o/r", "sha", time.monotonic() + 5
    )
    assert (list(runs), lost) == (list("BCDEZA"), "")
    assert runs["A"]["id"] is None and runs["Z"]["id"] == 9


def test_an_expired_owner_call_gets_no_time_to_collect_whatever_shape_its_deadline_has() -> None:
    """collection never outlives the owner activity's deadline: a kernel call (it carries
    `limit_seconds`) bounds it by its deadline, a datetime or an ISO text, both absolute"""
    with world() as w:
        ci, _ = red_world(w, ["test"])
        for gone in (datetime.now(UTC), datetime.now(UTC).isoformat()):
            logs = w.calls("actions/download-job-logs-for-workflow-run")
            spent = ci(call("checking") | {"deadline": gone, "limit_seconds": 0})
            assert spent is not None and spent["outcome"] == "red"
            assert w.calls("actions/download-job-logs-for-workflow-run") == logs


def test_the_observers_stay_past_its_saved_deadline_still_reads_the_log() -> None:
    """sy-ci-output-read-long-pytest: the observer's stay (no `limit_seconds`) carries the
    deadline the stay was entered with, which a run in progress outlasts (`running`): it is
    no bound on the look, so the log is read within the step's own timeout"""
    for gone in (datetime.now(UTC), datetime.now(UTC).isoformat()):
        with world() as w:
            ci, _ = red_world(w, ["test"], log=b"the job's last line\n")
            seen = ci(call("checking") | {"deadline": gone})
            assert seen is not None and seen["outcome"] == "red"
            assert w.calls("actions/download-job-logs-for-workflow-run") == 1
            (entry,) = seen["detail"]["output"]["checks"]
            assert entry["log"] == "the job's last line" and "failure" in entry


def test_a_merging_stay_past_its_fixed_deadline_reads_no_log() -> None:
    """sy-ci-output-read-long-pytest: only a checking stay's saved deadline can be passed by a
    run in progress; a merging stay's is fixed, so the observer's look at a red merge stay
    past it (no `limit_seconds`) makes no log request, as on main"""
    for gone in (datetime.now(UTC), datetime.now(UTC).isoformat()):
        with world() as w:
            _, head = red_world(w, ["test"], log=b"the job's last line\n")
            merge = MergeAdapter(w.port, w.target_of)
            seen = merge(approved_call("merging", head=head) | {"deadline": gone})
            assert seen is not None and seen["outcome"] == "conflict", seen
            assert seen["detail"]["failed"] == ["test"]
            assert w.calls("actions/download-job-logs-for-workflow-run") == 0


def test_a_name_lookup_runs_in_the_calling_thread_and_nothing_runs_after_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """a request resolves its host in the calling thread: no thread outlives the call"""
    import socket

    seen: list[threading.Thread] = []

    def slow(*args: Any, **more: Any) -> Any:
        seen.append(threading.current_thread())
        raise OSError("slow")

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    client = CheckOutput("1", PEM, base_url="http://slow.invalid:1")
    before = threading.active_count()
    with pytest.raises(GitHubError):
        client._get("/x", Token("t", "", {}), time.monotonic() + 5, 1000)
    assert seen == [threading.current_thread()] and threading.active_count() == before


def _listing_client(pages: list[Any]) -> CheckOutput:
    class Listed(CheckOutput):
        def _get(self, *args: Any, **more: Any) -> tuple[bytes, int]:
            page = pages.pop(0)
            if isinstance(page, Exception):
                raise page
            return page if isinstance(page, bytes) else json.dumps(page).encode(), 0

    return Listed("1", PEM, base_url="http://x")


def test_runs_without_a_time_sort_as_the_verdict_sorts_them() -> None:
    """a run with no time is older than any run with one, as in the verdict's own order"""
    run = {"status": "completed", "conclusion": "failure", "name": "A"}
    listing = [{**run, "id": 1, "started_at": "1"}, {**run, "id": 2}]
    client = _listing_client([{"total_count": 2, "check_runs": listing}])
    runs, _ = client._latest(Token("t", "", {}), "o/r", "sha", time.monotonic() + 5)
    assert runs["A"]["id"] == 1


def test_a_listing_cut_short_marks_the_output_it_kept_as_possibly_older() -> None:
    """a run read from a listing whose later page failed says its output may be older"""
    one = {"status": "completed", "conclusion": "failure", "name": "A", "id": 1, "started_at": "1"}
    client = _listing_client(
        [{"total_count": 101, "check_runs": [one] * 100}, GitHubError(0, "GET", "", "lost")]
    )
    client._logs_token = lambda *a: Token("t", "", {})  # type: ignore[method-assign]
    client._log = lambda *a: ("log", [], "", False)  # type: ignore[method-assign]
    client._json = lambda *a: {"steps": []}  # type: ignore[method-assign]
    unbounded = {"begun": time.monotonic(), "deadline": None}
    out = client.failed_output(Token("t", "", {}), "o/r", "sha", ["A"], unbounded)
    assert isinstance(out, dict)
    (found,) = out["checks"]
    assert found["title"].startswith("the listing was cut short") and found["log"] == "log"


def test_the_listing_stops_at_the_deadline_and_a_deep_reply_is_unavailable() -> None:
    """decoding a page is held to the deadline; a reply nested too deep is output unavailable"""
    run = {"status": "completed", "conclusion": "failure", "name": "A", "id": 1}
    client = _listing_client([{"total_count": 1, "check_runs": [run]}])
    runs, lost = client._latest(Token("t", "", {}), "o/r", "sha", time.monotonic() - 1)
    assert runs == {} and lost.startswith("output unavailable: ")
    deep = _listing_client([b"[" * 100_000 + b"]" * 100_000])
    runs, lost = deep._latest(Token("t", "", {}), "o/r", "sha", time.monotonic() + 5)
    assert runs == {} and lost.startswith("output unavailable: ")


def engine_bytes(value: Any) -> int:
    """Bytes of `value` as the engine's payload converter stores it: the engine's default JSON
    converter (temporalio.converter.JSONPlainPayloadConverter.to_payload) writes exactly this.
    Only src/sortyard/engine may import the SDK (tests/test_engine_boundary.py)."""
    return len(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())


def test_five_entries_whatever_the_names_and_the_conclusion_whole() -> None:
    """with 514 distinct long names the field has its fixed shares: five entries, each name
    whole or left to its index, the literal conclusion never cut, measured as the engine
    stores it; the names and the finding are whole, and the field takes what they leave, with
    five large outputs too"""
    heavy = {
        "output": {"title": "T" * 2000, "summary": "é\n" * BIG},
        "log": b"\xf0\x9f\x98\x80\n" * BIG,
    }
    for width in (67, 70, 137, 142, 1_200):
        names = [f"{n:03d}-".ljust(width, "n") for n in range(514)]
        with world() as w:
            light = {"output": {"title": "T", "summary": "S"}, "log": b"L\n"}
            ci, _ = red_world(w, names, first=heavy, **light)
            red = ci(call("checking"))
            assert red is not None
            detail = red["detail"]
            assert detail["failed"] == sorted(names), width
            if width >= 137:  # the whole names leave less than one entry's least: one line
                assert detail["output"] == NO_ROOM, width
                assert width > 142 or engine_bytes(red) <= 150_000
                continue
            checks = detail["output"]["checks"]
            assert len(checks) == 5 and engine_bytes(red) <= 150_000, width
            assert max(engine_bytes(red), len(json.dumps(red))) <= 150_000, width
            assert detail["finding"].count(",") == 513, width
            assert engine_bytes(detail["output"]) <= CAP
            assert [e["conclusion"] for e in checks] == ["failure"] * 5
            assert all("cut]" in e["log"] and "cut]" in e["summary"] for e in checks), width
            for e in checks:
                assert e["check"] == detail["failed"][e["index"]]


def test_a_client_without_the_output_call_still_answers_red() -> None:
    """the lane's own client (HttpGitHub) gives a red verdict with no output, never an error"""
    with world() as w:
        red_world(w, ["test"])
        plain = CiAdapter(HttpGitHub(APP_ID, PEM, base_url=w.port._base), w.target_of)
        red = plain(call("checking"))
        assert red is not None and red["outcome"] == "red"
        assert red["detail"]["finding"] == "checks failed: test"
        assert red["detail"]["output"] == "output unavailable: not read"


def test_an_older_run_does_not_replace_a_newer_run_that_cannot_be_read() -> None:
    """a newer run without an id still stands for the name, whatever is listed after it"""
    run = {"status": "completed", "started_at": "1", "completed_at": "1", "name": "A"}
    listing = [
        {**run, "completed_at": "3", "conclusion": "failure"},  # no id
        {**run, "id": 5, "conclusion": "failure"},  # older
    ]

    class Listed(CheckOutput):
        def _get(self, *args: Any, **more: Any) -> tuple[bytes, int]:
            return json.dumps({"total_count": 2, "check_runs": listing}).encode(), 0

    runs, _ = Listed("1", PEM, base_url="http://x")._latest(
        Token("t", "", {}), "o/r", "sha", time.monotonic() + 5
    )
    assert runs["A"]["id"] is None


def test_a_redirect_that_ends_early_is_not_readable_output() -> None:
    """a truncated redirect is an unreadable log, not a readable one"""
    with world() as w:
        ci, _ = red_world(w, ["test"], log=b"one\ntwo\n")

        def cut(seen: Any) -> None:
            w.fake.truncate = seen.operation == "actions/download-job-logs-for-workflow-run"

        w.fake.arriving = cut
        red = ci(call("checking"))
        assert red is not None and red["outcome"] == "red"
        assert red["detail"]["output"]["checks"][0]["log"].startswith("output unavailable: ")


def test_a_slow_name_lookup_never_outlasts_the_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """collection never outlives the owner activity's deadline, a name lookup included: with
    little time left none starts, and the one that starts has `LOOKUP` held back for it"""
    import socket

    looked: list[float] = []

    def slow(*args: Any, **more: Any) -> Any:
        looked.append(time.monotonic())
        time.sleep(0.3)
        raise socket.gaierror("slow")

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    client = CheckOutput("1", PEM, base_url="http://slow.invalid:1")
    for lookup, left in ((check_output.LOOKUP, 0.05), (0.5, 0.6)):
        monkeypatch.setattr(check_output, "LOOKUP", lookup)
        looked.clear()
        begun = time.monotonic()
        by = datetime.fromtimestamp(time.time() + left, UTC).isoformat()
        out = client.failed_output(
            Token("t", "", {}), "o/r", "sha", ["test"], {"begun": begun, "deadline": by}
        )
        assert time.monotonic() - begun < left + 0.1, (lookup, left)
        assert len(looked) == (lookup < 1), (lookup, left)
        assert isinstance(out, dict)
        assert out["checks"][0]["log"].startswith("output unavailable: ")


def test_an_unreadable_first_page_of_the_output_listing_marks_each_check() -> None:
    """a failed output listing marks the checks it would have read 'output unavailable', with
    why; the verdict and the names are as without it"""
    with world() as w:
        ci, _ = red_world(w, ["lint", "test"], log=b"L\n")
        listed = 0

        def lose(seen: Any) -> None:
            nonlocal listed
            listed += seen.operation == "checks/list-for-ref"
            # the verdict's listing is the first; the output's own is the second
            w.fake.truncate = seen.operation == "checks/list-for-ref" and listed == 2

        w.fake.arriving = lose
        red = ci(call("checking"))
        assert red is not None and red["outcome"] == "red" and listed == 2
        assert red["detail"]["failed"] == ["lint", "test"]
        out = red["detail"]["output"]
        assert "more" not in out and [e["index"] for e in out["checks"]] == [0, 1]
        for e in out["checks"]:
            assert e["title"].startswith("output unavailable: ") and e["log"] == e["title"]
            assert e["log"] != "output unavailable: not listed"  # why the listing failed
        assert w.calls("actions/download-job-logs-for-workflow-run") == 0


def test_a_merge_state_github_has_not_recomputed_after_green_checks_is_read_again() -> None:
    """Checks green and GitHub says `blocked` (it recomputes the merge state after a check run
    completes, not with it; seen on sortyard#266 two seconds after its check went green): the
    merging stay waits and reads it again, and merges once GitHub calls it mergeable. Only
    UNMERGEABLE_LOOKS looks on one head are a finding (`conflict`), the same on every look
    after."""
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        stays = Stays()
        merging = approved_call("merging", head=pull.head)
        adapter = MergeAdapter(w.port, w.target_of, count=stays.count)
        # Three looks wait, the fourth is the finding (about a minute at 15 s a pass).
        assert UNMERGEABLE_LOOKS == 4
        pull.blocked = True
        for look in (1, 2, 3):
            seen = adapter.observe(stays.read(merging))
            assert seen.outcome is None, look
            assert seen.detail[UNMERGEABLE] == {"head": pull.head, "count": look, "said": "blocked"}
            assert "read again" in seen.detail["waiting"]
        assert w.calls("pulls/merge") == 0
        pull.blocked = False
        merged = adapter.observe(stays.read(merging))
        assert merged.outcome == "merged" and pull.merges == 1
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        stays = Stays()
        merging = approved_call("merging", head=pull.head)
        adapter = MergeAdapter(w.port, w.target_of, count=stays.count)
        pull.blocked = True
        for _ in range(3):
            assert adapter(stays.read(merging)) is None
        last = adapter(stays.read(merging))
        assert last is not None and last["outcome"] == "conflict"
        assert last["detail"]["finding"] == "GitHub will not merge: blocked"
        assert adapter(stays.read(merging)) == last  # the same finding on every look after
        assert w.calls("pulls/merge") == 0 and not pull.merged


# --- sy-branch-reuse-after-merge: an admission pushes to its own branch, named for its sequence
# number (`branch_of(item, admission)`), never one an earlier admission's pull request is on; and
# a pushed head always has an open pull request (checks always run).

ADMISSIONS = {"ITEM-1": 7, "ITEM-2": 8, "ITEM-3": 9}  # each item's admission sequence number


def _earlier_pull(w: World, branch: str, *, merged: bool) -> FakePull:
    """A pull request of an earlier admission of the item, on `branch`, merged or closed."""
    head = w.fake.push(w.repo, branch)
    main = w.repo.refs["refs/heads/main"]
    pull = FakePull(len(w.repo.pulls) + 1, branch, "main", "earlier", head, main)
    pull.open, pull.merged = False, merged
    pull.merge_sha = head if merged else None
    w.repo.pulls.append(pull)
    return pull


def _target_of(tenant: str, item: str) -> Target:
    """The runtime's target: the item's branch is its admission's own."""
    assert tenant == TENANT
    return Target(REPO, "main", branch=branch_of(item, ADMISSIONS[item]))


def _brief_branch(item: str, admission: int, pushed: str | None = None) -> str:
    """The work branch a build's brief names, as the runtime gives it: the worker pushes there."""
    from sortyard.lane.worker import BUILD, FIX, REVIEW, Work, WorkerConfig, brief

    AGENTS = {mode: ("agent",) for mode in (BUILD, FIX, REVIEW)}
    branch = branch_of(item, admission, pushed)
    work = Work(LANE, REPO, {"outcome": "x"}, "main", branch=branch)
    asked = {**call("building", item=item), "limit_seconds": 600}
    return str(brief(BUILD, work, asked, WorkerConfig(agents=AGENTS))["branch"])


def test_an_item_whose_branch_has_a_merged_pull_request_pushes_to_a_new_branch_and_opens_one() -> (
    None
):
    """CASE 1. The item's default branch name has a merged pull request (an earlier admission's,
    as sy-layered-persistence's #328), and so has an earlier admission's own name: this
    admission's branch is named for its sequence number, the build is briefed to push there,
    the pull request opened is for that branch, and its checks decide checking. The name is the
    same on every ask (a restarted kernel's too): nothing is kept for it."""
    from sortyard.lane.github import PushAdapter

    with world() as w:
        default = _earlier_pull(w, BRANCH, merged=True)
        before = _earlier_pull(w, branch_of(ITEM, 3), merged=True)
        branch = branch_of(ITEM, ADMISSIONS[ITEM])
        assert branch == "sy/ITEM-1@a7" and branch not in (default.branch, before.branch)
        assert _brief_branch(ITEM, ADMISSIONS[ITEM]) == branch

        head = w.fake.push(w.repo, branch)  # what the worker's push leaves
        push = PushAdapter(w.port)
        push.ensure(REPO, branch, base="main", title="the item", body="Sortyard item ITEM-1.")
        new = w.repo.pull_of(branch)
        assert (new.open, new.head, new.base, new.title) == (True, head, "main", "the item")
        for old in (default, before):  # left as they were
            assert (old.open, old.merged) == (False, True)

        # The ci-adapter looks at the new pull request, and its checks decide.
        ci = CiAdapter(w.port, _target_of)
        assert ci(call("checking")) is None  # no checks yet: checking waits on this head
        w.fake.check(w.repo, head, "test")
        green = ci(call("checking"))
        assert green is not None and green["outcome"] == "green"
        assert green["detail"]["pull"] == new.number and green["detail"]["head"] == head
        # Restarted, or a later pull request opened on the default name: the same branch.
        w.open(ITEM)
        assert branch_of(ITEM, ADMISSIONS[ITEM]) == branch == _target_of(TENANT, ITEM).branch
        push.ensure(REPO, branch, base="main", title="the item", body="")
        assert [p.branch for p in w.repo.pulls if p.open] == [branch, BRANCH]
        assert w.repo.pull_of(branch).head == head


def test_an_item_readmitted_after_withdrawal_does_not_push_to_its_earlier_closed_pull_request() -> (
    None
):
    """CASE 2. An item admitted again after a withdrawal whose pull request was closed: it has a
    new admission sequence number, so its branch is a new one; the closed pull request's branch
    is not briefed, pushed to or reopened. A merged one of the default name is skipped too."""
    from sortyard.lane.github import PushAdapter

    with world() as w:
        merged = _earlier_pull(w, BRANCH, merged=True)
        withdrawn = _earlier_pull(w, branch_of(ITEM, 4), merged=False)  # closed at withdrawal
        withdrawn_head = withdrawn.head
        again = ADMISSIONS[ITEM]  # the admission after the withdrawal
        branch = branch_of(ITEM, again)
        assert branch not in (merged.branch, withdrawn.branch)
        assert _brief_branch(ITEM, again) == branch

        head = w.fake.push(w.repo, branch)
        PushAdapter(w.port).ensure(
            REPO, branch, base="main", title="again", body="Sortyard item ITEM-1."
        )
        assert w.repo.pull_of(branch).open and w.repo.pull_of(branch).head == head
        assert not withdrawn.open and withdrawn.head == withdrawn_head  # not pushed or reopened
        assert not merged.open and merged.merged
        assert [p.branch for p in w.repo.pulls if p.open] == [branch]
        seen = CiAdapter(w.port, _target_of).observe(call("checking"))
        assert seen.detail["head"] == head and seen.detail["pull"] == w.repo.pull_of(branch).number


def test_an_admissions_branch_is_never_another_items_of_now_or_before() -> None:
    """ITEM-1's admission 7 and the item ITEM-1-a7 (a valid id) get different refs, whichever
    naming that item has (the legacy `sortyard/<item>` or an admission's): no `@` is in an
    item id and no legacy name starts `sy/`. A build of ITEM-1 pushing with a lease on its own
    ref leaves the other item's branch and its commits where they were."""
    from sortyard.kernel.admission import ref_safe

    mine = branch_of(ITEM, ADMISSIONS[ITEM])
    assert mine == "sy/ITEM-1@a7"
    other = "ITEM-1-a7"
    assert ref_safe(other)
    theirs = {branch_of(other), *(branch_of(other, n) for n in range(1, 20))}
    assert mine not in theirs and not mine.startswith("sortyard/")
    with world() as w:
        legacy = w.fake.push(w.repo, branch_of(other))  # the other item's unmerged work
        head = w.fake.push(w.repo, mine)
        assert w.repo.refs[f"refs/heads/{branch_of(other)}"] == legacy
        assert w.repo.refs[f"refs/heads/{mine}"] == head != legacy


def test_an_item_that_pushed_before_the_upgrade_keeps_its_branch_for_briefs_and_lookups() -> None:
    """An active admission whose latest push record names `sortyard/ITEM-1` (the one branch
    there was before admissions named theirs): its next build is briefed for that branch, the
    worker's result names it for the push record, and the checking look finds its pull request
    there; it is not moved to `sy/ITEM-1@a7`, where it would start from the base."""
    from sortyard.lane.worker import worker_acts

    kept = branch_of(ITEM, ADMISSIONS[ITEM], BRANCH)  # the branch its push record names
    assert kept == BRANCH
    assert _brief_branch(ITEM, ADMISSIONS[ITEM], BRANCH) == BRANCH
    acts = worker_acts(json.dumps({"outcome": "built", "pushed": "b" * 40, "branch": BRANCH}))
    assert acts is not None and acts["branch"] == BRANCH
    assert "branch" not in (worker_acts(json.dumps({"outcome": "built", "branch": BRANCH})) or {})
    with world() as w:
        pull = w.open(ITEM)  # pushed and its pull request opened before the upgrade
        ci = CiAdapter(w.port, lambda t, i: Target(REPO, "main", branch=kept))
        seen = ci.observe(call("checking"))
        assert seen.detail["head"] == pull.head and seen.detail["pull"] == pull.number
        assert w.repo.pulls == [pull]  # none opened on a new branch


def test_a_branch_named_with_a_plus_is_parsed_from_the_workers_result_and_kept_exactly() -> None:
    """A legacy branch with a suffix (`sortyard/ITEM-1+2`) that the worker's result names is
    recorded with the push, and is the branch the item's next brief and pull request lookup
    use: not `sortyard/ITEM-1`, whose pull request merged."""
    from sortyard.lane.github import PushAdapter
    from sortyard.lane.worker import worker_acts

    suffixed = f"{BRANCH}+2"
    acts = worker_acts(json.dumps({"outcome": "built", "pushed": "c" * 40, "branch": suffixed}))
    assert acts is not None and acts["branch"] == suffixed
    assert branch_of(ITEM, ADMISSIONS[ITEM], suffixed) == suffixed
    assert _brief_branch(ITEM, ADMISSIONS[ITEM], suffixed) == suffixed
    with world() as w:
        _earlier_pull(w, BRANCH, merged=True)
        head = w.fake.push(w.repo, suffixed)
        push = PushAdapter(w.port)
        to = Target(REPO, "main", branch=branch_of(ITEM, ADMISSIONS[ITEM], suffixed))
        ci = CiAdapter(w.port, lambda t, i: to)
        seen = push.look(ci, call("checking"), to, title="the item", body="Sortyard item.")
        assert seen.outcome is None  # a pull request opened for the pushed head: checks run
        assert w.repo.pull_of(suffixed).open and w.repo.pull_of(suffixed).head == head


def test_an_admission_whose_push_record_names_no_branch_stops_instead_of_guessing() -> None:
    """CASE 4. An active admission whose latest push record names no branch (written before
    records named one) and whose Job pushed to `sortyard/ITEM-1+2`: its branch is never guessed
    as `sortyard/ITEM-1` (whose earlier pull request merged) nor its admission's new name. No
    brief is made for it, no pull request is looked up or opened, and the item stops with the
    reason 'branch of this admission unknown after upgrade'; nothing is pushed, reset or
    deleted."""
    from sortyard.lane.github import BRANCH_UNKNOWN, BranchUnknown, PushAdapter
    from sortyard.lane.worker import BUILD, FIX, REVIEW, Work, WorkerConfig, brief

    assert BRANCH_UNKNOWN == "branch of this admission unknown after upgrade"
    with pytest.raises(BranchUnknown, match=BRANCH_UNKNOWN):
        branch_of(ITEM, ADMISSIONS[ITEM], "")  # `ItemSpec.pushed` of a branchless record
    agents = {mode: ("agent",) for mode in (BUILD, FIX, REVIEW)}
    work = Work(LANE, REPO, {"outcome": "x"}, "main", unknown=True)
    asked = {**call("building", item=ITEM), "limit_seconds": 600}
    with pytest.raises(BranchUnknown):
        brief(BUILD, work, asked, WorkerConfig(agents=agents))
    with world() as w:
        merged = _earlier_pull(w, BRANCH, merged=True)
        head = w.fake.push(w.repo, f"{BRANCH}+2")
        refs = dict(w.repo.refs)
        unknown = Target(REPO, "main", unknown=True)
        push, ci = PushAdapter(w.port), CiAdapter(w.port, lambda t, i: unknown)
        merge = MergeAdapter(w.port, lambda t, i: unknown)
        for adapter in (ci, merge):
            stay = call("checking" if adapter is ci else "merging", head=head)
            with pytest.raises(BranchUnknown):
                push.look(adapter, stay, unknown, title="the item", body="Sortyard item.")
        assert w.repo.pulls == [merged]  # the merged one is not taken, none is opened
        assert w.repo.refs[f"refs/heads/{BRANCH}+2"] == head
        assert w.repo.refs == refs  # nothing pushed, reset or deleted


def test_a_pushed_head_with_no_open_pull_request_is_never_left_in_checking() -> None:
    """CASE 3. A checking stay whose pushed head (on its admission's branch) has no pull request:
    the push adapter opens one (the stay waits for the next look, which sees its checks), or,
    when GitHub refuses to open one (no branch: 422; no permission: 403), the stay ends at once
    by its failure route with a reason naming the missing pull request; it never waits out its
    limit in checking. An answer that may pass (a 502) waits for the next look. The limit's
    probe looks the same way."""
    from sortyard.kernel.item import ENDED
    from sortyard.lane.github import NO_PULL, PushAdapter
    from tests.fake_github import Fault

    with world() as w:
        push, ci, checking = PushAdapter(w.port), CiAdapter(w.port, _target_of), call("checking")
        mine = branch_of(ITEM, ADMISSIONS[ITEM])
        head = w.fake.push(w.repo, mine)  # pushed, and no pull request
        assert ci(checking) is None and ci.observe(checking).detail[NO_PULL] == mine

        def look(adapter: CiAdapter, asked: dict[str, Any]) -> Any:
            target = _target_of(TENANT, asked["item"])
            return push.look(adapter, asked, target, title="the item", body="Sortyard item.")

        opened = look(ci, checking)
        assert opened.outcome is None and "opened" in opened.detail["waiting"]
        pull = w.repo.pull_of(mine)
        assert (pull.open, pull.head, pull.base) == (True, head, "main")
        w.fake.check(w.repo, head, "test")
        green = look(ci, checking)
        assert green.outcome == "green" and green.detail["pull"] == pull.number
        assert len(w.repo.pulls) == 1  # opened once, however often it looks

        # GitHub will not open one (the branch is not there): the stay ends, naming it.
        reply = look(ci, call("checking", item="ITEM-2")).reply()
        assert reply is not None and reply["outcome"] == ENDED
        assert reply["detail"]["route"] == "failure"
        assert "no pull request for branch sy/ITEM-2@a8" in reply["detail"]["reason"]
        assert len(w.repo.pulls) == 1

        # A permanent refusal of the create (403), at a look and at the limit's probe alike.
        third = "ITEM-3"
        w.fake.push(w.repo, branch_of(third, ADMISSIONS[third]))
        probe = {**call("checking", item=third), "cause": LIMIT_STATUS}
        limit = CiAdapter(w.port, _target_of, lambda: False)  # the CI provider is up
        for adapter, asked in ((ci, call("checking", item=third)), (limit, probe)):
            w.fake.refuse_once("pulls/create", 403)
            refusal = look(adapter, asked).reply()
            assert refusal is not None and refusal["outcome"] == ENDED, asked
            assert refusal["detail"]["route"] == "failure"
            assert "no pull request for branch sy/ITEM-3@a9" in refusal["detail"]["reason"]
            assert "403" in refusal["detail"]["reason"]
        # One that may pass waits, and the next look opens it.
        w.fake.fail_next(*[Fault(502)] * 8, operation="pulls/create")
        waits = look(ci, call("checking", item=third))
        assert waits.outcome is None and waits.detail[NO_PULL] == "sy/ITEM-3@a9"
        w.fake._faults.clear()
        look(ci, call("checking", item=third))
        assert w.repo.pull_of("sy/ITEM-3@a9").open


def test_the_checking_owners_reply_naming_the_missing_pull_request_ends_the_stay_at_once() -> None:
    """CASE 3, through the item workflow: a built head with no pull request, which GitHub
    refuses to open (403), is answered `@ended` by the checking owner itself (no observer
    signal). The stay ends then by its failure route, with the reason naming the missing pull
    request: it does not wait out checking's limit, and the reason is not lost to an unknown
    outcome."""
    from sortyard.lane.github import PushAdapter

    events: list[Mapping[str, Any]] = []
    with world() as w:
        push, ci = PushAdapter(w.port), CiAdapter(w.port, _target_of)

        def executor(asked: Mapping[str, Any]) -> Mapping[str, Any]:
            # Pushed to the admission's branch; no pull request opened.
            w.fake.push(w.repo, branch_of(asked["item"], ADMISSIONS[asked["item"]]))
            w.fake.refuse_once("pulls/create", 403)
            return {"outcome": "built"}

        def checking(asked: Mapping[str, Any]) -> Mapping[str, Any] | None:
            target = _target_of(asked["tenant"], asked["item"])
            return push.look(ci, asked, target, title="t", body="").reply()

        scripted = Owners(decisions=[{"answer": "wait", "reverse": "send another answer"}])
        owners: dict[str, Owner] = {
            state.owner: scripted.owner for state in verify_table().states.values() if state.owner
        }
        owners |= {"executor": executor, CI_OWNER: checking}
        registry = Registry()
        register(
            registry,
            owners=owners,
            decide=scripted.decide,
            record=events.append,
            table=verify_table(),
        )

        async def scenario() -> None:
            async with time_skipping_engine() as skipping:
                engine = skipping.engine
                worker = asyncio.create_task(engine.run_worker(registry))
                try:
                    started = await start_item(engine, ITEM, tenant=TENANT, table=verify_table())
                    await until(
                        lambda: engine.recorded(started),
                        lambda r: r.idle and bool([e for e in events if e.get("ended")]),
                        "checking ended naming the missing pull request",
                    )
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

        asyncio.run(scenario())
        (ended,) = [e for e in events if e.get("ended")]
        assert "no pull request for branch sy/ITEM-1@a7" in ended["ended"]
        assert ended["cause"] == "owner-failed" and ended.get("outcome") != "@ended"
        assert not w.repo.pulls


# sy-merge-queue-retry-reenqueue: the merge adapter keeps and reads the queue state of a head
# by item and head, in the store on a migrated Postgres (Items.queue_head, Items.keep_queue,
# migration 0053), never by the stay or dispatch whose call saw it. Two items share one pull
# request's head here (their targets name one branch), so each item's state is its own.

QUEUE_TENANT = "walwarden"


def _enter(opener: Callable[..., Any], item: str, sequence: int, state: str) -> None:
    """The item's workflow records a stay of `state` (as record_item_transition writes it)."""
    with opener(autocommit=True) as conn, conn.transaction():
        conn.execute("SELECT set_config('sortyard.recording_transition', 'on', true)")
        conn.execute(
            "INSERT INTO sortyard.item_run (workspace_id, item_id, sequence, state, state_kind,"
            " reason, cause, entered_at, event_id, dispatch)"
            " VALUES (%s, %s, %s, %s, 'work', 'r', 'outcome', now(), %s, %s)",
            (QUEUE_TENANT, item, sequence, state, f"ev-{item}-{sequence}", sequence),
        )
        conn.execute(
            "UPDATE sortyard.item SET sequence = %s, state = %s"
            " WHERE workspace_id = %s AND id = %s",
            (sequence, state, QUEUE_TENANT, item),
        )


@contextmanager
def _queue_lane(
    queue: bool = True,
) -> Iterator[tuple[Any, Any, MergeAdapter, Any, Callable[..., Any]]]:
    """The fake GitHub with an approved, green pull request (its base requiring a merge queue
    unless not `queue`), ITEM-1 and ITEM-2 in the store, and the merge adapter as the runtime
    wires it to the store (`count`, `saved`, `queue_of`, `keep_queue`)."""
    import functools

    import psycopg
    import psycopg.conninfo
    from psycopg.types.json import Jsonb

    from sortyard.kernel.ledger import Ledger
    from sortyard.kernel.store import Items
    from tests.api_harness import INSTALLATION
    from tests.pg import migrated_database
    from tests.test_github_contract import BRANCH, REPO, _approved_green, github

    for db in migrated_database():
        info = psycopg.conninfo.make_conninfo(dbname=db.name)
        opener = functools.partial(psycopg.connect, info)
        with opener(autocommit=True) as conn:
            conn.execute(
                "INSERT INTO sortyard.installation (doc) VALUES (%s)", [Jsonb(INSTALLATION)]
            )
            doc = {"id": QUEUE_TENANT, "installation_id": INSTALLATION["id"], "name": QUEUE_TENANT}
            conn.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(doc)])
        ledger = Ledger(opener)
        for item in ("ITEM-1", "ITEM-2"):
            ledger.create_item(tenant=QUEUE_TENANT, item=item, project="p", title=item)
        items = Items(opener)
        with github() as (fake, port):
            pull = _approved_green(fake, port, queue=queue)
            adapter = MergeAdapter(
                port,
                lambda tenant, item: Target(REPO, "main", branch=BRANCH),
                count=items.count_in_stay,
                saved=items.stay_detail,
                queue_of=items.queue_head,
                keep_queue=items.keep_queue,
            )
            yield fake, pull, adapter, items, opener
        fake.verify()


def _merge_call(
    head: str, dispatch: int, *, item: str = "ITEM-1", observer: bool = False, **more: Any
) -> dict[str, Any]:
    from sortyard.kernel.item import MERGE_QUEUE
    from sortyard.kernel.states import shipped
    from tests.test_github_contract import _merging

    call = _merging(head, outcomes=sorted(shipped().state("merging").next), **{MERGE_QUEUE: True})
    call.update({"dispatch": dispatch, "item": item, "tenant": QUEUE_TENANT})
    call.update(more)
    if observer:  # an observer's look: the open stay as the store reads it
        call["entered_at"] = "2026-12-18T10:00:00+00:00"
    return call


def _enqueues(fake: Any) -> int:
    return sum(1 for kind, *_ in fake.graphql if kind == "mutation")


@requires_postgres
def test_a_retry_in_a_new_dispatch_reads_the_heads_queue_state_by_item_and_head() -> None:
    """CASE 1 and 2: an observer's look in a dispatch whose stay the store no longer holds open
    enqueues the head; the retry in a new dispatch reads that state by item and head, answers
    queued, and enqueues nothing; once an operator removed it, every later retry answers
    no-progress (a person's) and enqueues nothing. Another item with the same head has its own
    state: it reads nothing of ITEM-1's, and is enqueued as normal."""
    from sortyard.kernel.item import NO_PROGRESS, QUEUED_OUTCOME
    from tests.test_github_contract import REPO

    with _queue_lane() as (fake, pull, adapter, items, _):
        head = pull.head
        assert adapter.observe(_merge_call(head, 4, observer=True)).outcome is None
        assert _enqueues(fake) == 1 and pull.queued is not None
        retry = adapter.observe(_merge_call(head, 5, action="update-branch"))
        assert retry.outcome == QUEUED_OUTCOME and _enqueues(fake) == 1
        fake.eject(fake.repos[REPO], pull, "MANUAL")  # an operator removes it
        for dispatch in (6, 7):
            again = adapter.observe(_merge_call(head, dispatch, action="update-branch"))
            assert again.outcome == NO_PROGRESS, again
            assert "not enqueued again" in again.detail["finding"]
        assert _enqueues(fake) == 1 and pull.queued is None
        # ITEM-2, at the same head: none of ITEM-1's state is its; it is enqueued.
        other = adapter.observe(_merge_call(head, 3, item="ITEM-2"))
        assert other.outcome == QUEUED_OUTCOME, other
        assert _enqueues(fake) == 2 and pull.queued is not None
        assert items.queue_head(QUEUE_TENANT, "ITEM-2", head)["removed"] is None
        assert items.queue_head(QUEUE_TENANT, "ITEM-1", head)["removed"]


@requires_postgres
def test_an_operator_removal_is_kept_even_when_the_head_is_queued_again_and_ejected() -> None:
    """CASE 2: the operator's removal is kept for the item and head. Someone adds the pull
    request to the queue again by hand and its checks there fail: the item still goes to a
    person (no-progress), never back to its checks, and no retry enqueues the head."""
    from sortyard.kernel.item import NO_PROGRESS
    from tests.test_github_contract import REPO

    with _queue_lane() as (fake, pull, adapter, _, _):
        repo, head = fake.repos[REPO], pull.head
        assert adapter.observe(_merge_call(head, 4)).outcome is not None
        fake.eject(repo, pull, "MANUAL")
        assert adapter.observe(_merge_call(head, 4, observer=True)).outcome == NO_PROGRESS
        pull.queued = fake.commit(repo, [head])  # added again by hand
        fake.check(repo, pull.queued, "test", "failure", output={"title": "T", "summary": "S"})
        fake.eject(repo, pull, "FAILED_CHECKS")
        for dispatch in (5, 6):
            seen = adapter.observe(_merge_call(head, dispatch, action="update-branch"))
            assert seen.outcome == NO_PROGRESS, seen
        assert _enqueues(fake) == 1 and pull.queued is None


@requires_postgres
def test_an_ejected_head_is_enqueued_again_only_after_the_item_went_back_to_its_checks() -> None:
    """The first ejection answers moved. A retry in a new dispatch before the item has
    entered its checks answers moved again and enqueues nothing; once the item has been back
    to its checks, the head, green again, is enqueued from its next merging stay (CASE 3: and
    a new head, a fix pushed, is enqueued as normal)."""
    from tests.test_github_contract import BRANCH, REPO

    with _queue_lane() as (fake, pull, adapter, _, opener):
        repo, first = fake.repos[REPO], pull.head
        _enter(opener, "ITEM-1", 1, "merging")
        assert adapter.observe(_merge_call(first, 1)).outcome is not None  # queued
        fake.check(repo, pull.queued, "test", "failure", output={"title": "T", "summary": "S"})
        fake.eject(repo, pull, "FAILED_CHECKS")
        assert adapter.observe(_merge_call(first, 1, observer=True)).outcome == "moved"
        _enter(opener, "ITEM-1", 2, "merging")  # the limit's retry, before the moved arrived
        assert adapter.observe(_merge_call(first, 2, action="update-branch")).outcome == "moved"
        assert _enqueues(fake) == 1 and pull.queued is None
        _enter(opener, "ITEM-1", 3, "checking-after-fix")
        _enter(opener, "ITEM-1", 4, "merging")
        assert adapter.observe(_merge_call(first, 4)).outcome is not None
        assert _enqueues(fake) == 2 and pull.queued is not None  # enqueued again
        fake.eject(repo, pull, "MANUAL")
        fake.push(repo, BRANCH)  # a fix pushes a new head
        assert pull.head != first
        fake.check(repo, pull.head, "test")
        assert adapter.observe(_merge_call(pull.head, 6)).outcome is not None
        assert _enqueues(fake) == 3 and pull.queued is not None


@requires_postgres
def test_a_second_head_in_one_stay_leaves_the_first_heads_removal_in_place() -> None:
    """Each head's state is its own: a second head enqueued in the same stay does not
    overwrite the first's removal, so the branch back at the first head is not enqueued."""
    from sortyard.kernel.item import NO_PROGRESS
    from tests.test_github_contract import BRANCH, REPO

    with _queue_lane() as (fake, pull, adapter, _, _):
        repo, first = fake.repos[REPO], pull.head
        assert adapter.observe(_merge_call(first, 4)).outcome is not None
        fake.eject(repo, pull, "MANUAL")
        assert adapter.observe(_merge_call(first, 4, observer=True)).outcome == NO_PROGRESS
        second = fake.push(repo, BRANCH)
        fake.check(repo, second, "test")
        assert adapter.observe(_merge_call(second, 4)).outcome is not None
        assert _enqueues(fake) == 2
        fake.eject(repo, pull, "MANUAL")
        pull.head = repo.refs[f"refs/heads/{BRANCH}"] = first  # the branch back at the first
        seen = adapter.observe(_merge_call(first, 4, action="update-branch"))
        assert seen.outcome == NO_PROGRESS and _enqueues(fake) == 2


@requires_postgres
@pytest.mark.parametrize("answer", ["late", "lost"])
def test_a_head_removed_before_the_enqueues_save_is_never_enqueued_by_the_retry(
    answer: str,
) -> None:
    """sy-merge-queue-retry-reenqueue, review run 6 finding 0: GitHub takes dispatch 4's
    observer's enqueue; before that call's save lands (`late`: its answer comes after; `lost`:
    its answer never comes) the stay closes, dispatch 5 opens and an operator removes the head.
    The retry of dispatch 5 (and of 6) answers no-progress and never sends a second enqueue."""
    from sortyard.kernel.item import NO_PROGRESS
    from tests.test_github_contract import REPO

    with _queue_lane() as (fake, pull, adapter, items, opener):
        head, port = pull.head, adapter._port
        sent = port.enqueue  # type: ignore[attr-defined]
        retries: list[Any] = []

        def put(*args: Any) -> Any:
            entry = sent(*args)  # GitHub took it; this call has saved nothing after it yet
            assert pull.queued is not None and _enqueues(fake) == 1
            _enter(opener, "ITEM-1", 5, "merging")  # dispatch 4's stay closes
            fake.eject(fake.repos[REPO], pull, "MANUAL")  # an operator removes the head
            retries.append(adapter.observe(_merge_call(head, 5, action="update-branch")))
            if answer == "lost":
                raise GitHubError(0, "POST", "/graphql", "connection reset")
            return entry

        port.enqueue = put  # type: ignore[attr-defined]
        _enter(opener, "ITEM-1", 4, "merging")
        if answer == "lost":
            with pytest.raises(GitHubError):
                adapter.observe(_merge_call(head, 4, observer=True))
        else:
            assert adapter.observe(_merge_call(head, 4, observer=True)).outcome is None
        (retry,) = retries
        assert retry.outcome == NO_PROGRESS, retry
        assert "not enqueued again" in retry.detail["finding"]
        _enter(opener, "ITEM-1", 6, "merging")
        again = adapter.observe(_merge_call(head, 6, action="update-branch"))
        assert again.outcome == NO_PROGRESS, again
        assert _enqueues(fake) == 1 and pull.queued is None
        assert items.queue_head(QUEUE_TENANT, "ITEM-1", head)["removed"]


@requires_postgres
def test_an_enqueue_github_refuses_leaves_the_head_free_to_be_enqueued() -> None:
    """GitHub answers that it did not take the head (422): the head is not kept as enqueued,
    and the next look enqueues it."""
    from sortyard.kernel.item import QUEUED_OUTCOME

    with _queue_lane() as (fake, pull, adapter, items, _):
        head, port = pull.head, adapter._port
        sent = port.enqueue  # type: ignore[attr-defined]

        def refused(*args: Any) -> Any:
            port.enqueue = sent  # type: ignore[attr-defined]
            raise GitHubError(422, "POST", "/graphql", "not mergeable yet")

        port.enqueue = refused  # type: ignore[attr-defined]
        first = adapter.observe(_merge_call(head, 4, observer=True))
        assert first.outcome is None and "did not take" in first.detail["waiting"], first
        kept = items.queue_head(QUEUE_TENANT, "ITEM-1", head) or {}
        assert _enqueues(fake) == 0 and kept.get("queued") is None, kept
        assert adapter.observe(_merge_call(head, 4)).outcome == QUEUED_OUTCOME
        assert _enqueues(fake) == 1 and pull.queued is not None


#: A field error GitHub answers beside an enqueue it took (a partial GraphQL reply).
FIELD_ERROR = {
    "type": "FORBIDDEN",
    "path": ["enqueuePullRequest", "mergeQueueEntry", "headCommit"],
    "message": "Resource not accessible by integration",
}


#: GitHub refusing the mutation itself: the error is of the root field, no field below it.
ROOT_ERROR = {
    "type": "UNPROCESSABLE",
    "path": ["enqueuePullRequest"],
    "message": "Expected head oid does not match the pull request's head",
}


@requires_postgres
def test_a_partial_enqueue_answer_keeps_the_head_and_a_removal_is_never_re_enqueued() -> None:
    """sy-merge-queue-retry-reenqueue, review run 6 finding 0 (round 2): GitHub takes the
    observer's enqueue and answers it with a field error beside the `enqueuePullRequest` it
    answered (a partial GraphQL reply). That is no refusal: the head stays kept by item and
    head. An operator removes it; the retry in a new dispatch (and the next) answers
    no-progress and never sends a second enqueue for the same SHA."""
    from sortyard.kernel.item import NO_PROGRESS
    from tests.test_github_contract import REPO

    with _queue_lane() as (fake, pull, adapter, items, opener):
        head = pull.head
        fake.partial_enqueues.append([FIELD_ERROR])
        _enter(opener, "ITEM-1", 4, "merging")
        with pytest.raises(GitHubError) as raised:
            adapter.observe(_merge_call(head, 4, observer=True))
        assert raised.value.status == 0 and not refused(raised.value)
        assert _enqueues(fake) == 1 and pull.queued is not None  # GitHub took it
        fake.eject(fake.repos[REPO], pull, "MANUAL")  # an operator removes the head
        for dispatch in (5, 6):  # dispatch 4's stay closes; the retries, each a new dispatch
            _enter(opener, "ITEM-1", dispatch, "merging")
            retry = adapter.observe(_merge_call(head, dispatch, action="update-branch"))
            assert retry.outcome == NO_PROGRESS, retry
            assert "not enqueued again" in retry.detail["finding"]
        assert _enqueues(fake) == 1 and pull.queued is None
        assert items.queue_head(QUEUE_TENANT, "ITEM-1", head)["removed"]


def test_only_a_graphql_answer_with_no_data_is_read_as_a_refusal() -> None:
    """The adapter's one GraphQL entry (`_graphql`, every query and mutation): errors with no
    data, or every field null by the root field's own error, are a refusal (422); errors
    beside a field GitHub answered, or of a field below a root field it ran (a partial reply,
    to a mutation or a read), are not (0, the answer does not say)."""
    replies: list[Any] = []

    class Port(HttpGitHub):
        def __init__(self) -> None:
            self._minted: deque[str] = deque()

        def _call(self, *args: Any, **kwargs: Any) -> Any:
            return replies.pop(0)

    port, token = Port(), Token("t", "2026-12-21T00:00:00Z", {})
    errors = [FIELD_ERROR]
    for reply, status in [
        # Executed, a field below the root erring and nulling up to `data`: GitHub ran it.
        ({"data": None, "errors": errors}, 0),
        ({"data": None, "errors": [ROOT_ERROR]}, 422),
        # No `data` at all: a request GitHub never executed, whatever the error names.
        ({"errors": errors}, 422),
        # A field error below the mutation, its non-null field nulling the whole payload:
        # GitHub ran `enqueuePullRequest` (review run 6 finding 0, round 3), no refusal.
        ({"data": {"enqueuePullRequest": None}, "errors": errors}, 0),
        # The mutation itself refused (its root field's error, or one of no field): 422.
        ({"data": {"enqueuePullRequest": None}, "errors": [ROOT_ERROR]}, 422),
        ({"data": {"enqueuePullRequest": None}, "errors": [{"message": "no"}]}, 422),
        ({"data": {"enqueuePullRequest": {"mergeQueueEntry": None}}, "errors": errors}, 0),
        ({"data": {"repository": {"pullRequest": None}}, "errors": errors}, 0),
        ({"data": "garbled", "errors": errors}, 0),
    ]:
        replies.append(reply)
        with pytest.raises(GitHubError) as raised:
            port._graphql(token, "query", {})
        assert raised.value.status == status, reply


@requires_postgres
def test_without_a_merge_queue_the_merge_adapter_keeps_no_queue_state() -> None:
    """CASE 4: a lane whose base requires no queue merges as today; no queue state is kept."""
    with _queue_lane(queue=False) as (fake, pull, adapter, items, opener):
        assert adapter.observe(_merge_call(pull.head, 4)).outcome == "merged"
        assert _enqueues(fake) == 0 and items.queue_head(QUEUE_TENANT, "ITEM-1", pull.head) is None
        with opener() as conn:
            assert conn.execute("SELECT count(*) FROM sortyard.merge_queue_head").fetchone() == (0,)


@requires_postgres
def test_a_pull_request_shows_its_reviews_in_one_comment_with_no_word_of_a_finding(
    tmp_path: pathlib.Path,
) -> None:
    """What a pull request's reader sees of its reviews (sy-review-result-on-the-pull), as the
    running service writes it: one comment with the counts and a link, edited after each review,
    and nothing else, so no word of a finding. GitHub fails one item's first comment, and answers
    the other's first edit as if the comment were gone: both items go on, each one's next comment
    is whole and still its only one, and another App's comment like it is left alone."""
    review = "review-introduce-security-then-approve"  # one other; after the fix, one security
    actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": review}
    items = ("ITEM-1", "ITEM-2")
    other = "<!-- sortyard:review-result -->\n\nanother App's"

    async def scenario() -> None:
        async with runtime_harness.world(tmp_path, adopted=None, actions=actions) as w:
            w.env["SORTYARD_OBSERVER_INTERVAL_SECONDS"] = (
                "0.1"  # how often the comments' loop looks
            )
            w.env["SORTYARD_CONSOLE_URL"] = "https://sortyard.example"
            w.fake.fail_next(Fault(502), operation="issues/create-comment")
            for item in items:
                assert w.admit(item, needs=["secret:MODEL_API_KEY"]).status == 201
            service = runtime_harness.Service(w)
            lines: dict[str, list[str]] = {item: [] for item in items}

            async def reach(state: str, held: str) -> None:
                w.held = {f"{item}:{held}" for item in items}
                reached = lambda: {w.states()[i] for i in items} == {state}  # noqa: E731
                await runtime_harness.drive(w, service, reached, f"both items {state}")

            def pull_of(item: str) -> FakePull:
                return w.repo.pull_of(w.branch(item))

            async def shown(state: str, *of: str) -> None:
                """The whole of what Sortyard says on the pull request of each item `of`."""
                want = {
                    item: [
                        "<!-- sortyard:review-result -->\n\n**Sortyard reviewed this change**\n\n"
                        + "\n".join(lines[item])
                        + f"\n\n{state}\n\n[Read the findings in the console]"
                        f"(https://sortyard.example/console/items/{item})"
                    ]
                    for item in of
                }

                async def said() -> dict[str, list[str]]:
                    return {i: [c for c in pull_of(i).comments if c != other] for i in of}

                await until(said, lambda now: now == want, f"the comments {want}")

            try:
                await reach("fixing", "fix")
                for item in items:
                    lines[item].append(f"- Review 1 of {pull_of(item).head}: 1 finding (1 other).")

                async def commented() -> list[str]:
                    return [item for item in items if pull_of(item).comments]

                (first,) = await until(commented, lambda now: len(now) == 1, "one comment")
                await shown("It goes on: no person is needed now.", first)
                (late,) = {*items} - {first}
                assert not w.fake.faulted() and pull_of(late).comments == []
                pull_of(late).comments.append(other)
                pull_of(late).commenters[0] = "other[bot]"

                await reach("reviewing", "review")
                await shown("It goes on: no person is needed now.", *items)
                gone = w.fake.refuse_once("issues/update-comment", 404)
                await reach("fixing", "fix")
                for item in items:
                    lines[item].append(
                        f"- Review 2 of {pull_of(item).head}: 1 finding (1 security); after the fix"
                        " 1 answered, 1 still open (1 security)."
                    )

                async def refused() -> bool:
                    return gone()

                await until(refused, bool, "the refused edit")
                await reach("reviewing", "review")
                await shown("It goes on: no person is needed now.", *items)

                await reach("merged", "nothing")
                for item in items:
                    lines[item].append(
                        f"- Review 3 of {pull_of(item).head}: no findings; after the fix"
                        " 1 answered, 0 still open."
                    )
                await shown("Merged.", *items)
                assert pull_of(late).comments[0] == other
            finally:
                await service.kill()

    asyncio.run(scenario())
