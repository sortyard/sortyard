"""Acceptance (SY-V3-GITHUB-PORT): checking, merging and the repository probe run on the GitHub
port.

Our code is real throughout: the adapters, the HTTP client, and for the last test the running
service. GitHub is the strict fake of `tests/fake_github.py`,
served over real HTTP and held to GitHub's published API description; every test ends by
asking it for violations. No test waits a fixed time.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import pathlib
import traceback
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import Mock

import pytest

from sortyard.kernel.capabilities import Need, load
from sortyard.kernel.item import APPROVED as APPROVED_HEAD
from sortyard.kernel.item import LIMIT_STATUS
from sortyard.lane.github import (
    CONFLICTED,
    UNMERGEABLE,
    UNMERGEABLE_LOOKS,
    CiAdapter,
    GitHub,
    GitHubError,
    MergeAdapter,
    Pull,
    RepositoryProbe,
    Target,
    Token,
    branch_of,
    observe_external_merge,
)
from sortyard.lane.retry import Policy
from sortyard.services.check_output import CheckOutput
from tests import runtime_harness
from tests.fake_github import APP_ID, KEY, PEM, FakeGitHub, FakePull, FakeRepo, Fault, serving
from tests.kernel_db import database
from tests.kernel_harness import until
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


class _MergesTwice(_Wrapped):
    """Each merge call is made twice: what a call delivered twice at once does."""

    def merge(self, token: Token, repository: str, number: int, head: str, method: str) -> str:
        self._port.merge(token, repository, number, head, method)
        return self._port.merge(token, repository, number, head, method)


def test_a_short_network_fault_does_not_fail_the_repository_probe() -> None:
    """A write with no answer is tried again; a push whose delete never gets one passes."""
    with world() as w:
        probe = RepositoryProbe(w.port, sleep=lambda seconds: None)
        need, before = Need.parse(f"repository:{REPO}"), dict(w.repo.refs)
        w.fake.fail_next(Fault(), operation="git/create-ref")
        w.fake.fail_next(Fault(), Fault(502), operation="git/delete-ref")
        assert probe(need, LANE).passed and w.repo.refs == before
        w.fake.fail_next(*[Fault()] * 4, operation="git/delete-ref")
        result = probe(need, LANE)
        (left,) = w.repo.refs.keys() - before.keys()
        assert result.passed and left in result.output and not w.fake.faulted()
        # One refusal fails the probe at once. A branch it did not push is never deleted.
        w.fake.fail_next(Fault(403), operation="git/delete-ref")
        assert not probe(need, LANE).passed and len(w.repo.refs) == len(before) + 2
        taken = RepositoryProbe(w.port, unique=lambda: left.rpartition("/")[2])
        assert not taken(need, LANE).passed and left in w.repo.refs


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


# --- the output of failed checks (sy-fix-brief-check-output) -------------------------------------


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
