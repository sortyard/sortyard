"""Acceptance (sy-hiccups-cancelled-rerun, owner intent I128 and its addendum): a cancelled check
is re-run, never read as a failure of the change.

Through the CI adapter against the strict fake GitHub: a head whose failed wanted checks' latest
runs were all cancelled is not red. Each such run is asked to re-run once (POST
/repos/{repo}/actions/jobs/{id}/rerun, a check run's id being its job's), a check at most twice on
a head, and the look waits with the reason `cancelled: re-run requested`, the re-run ids kept in
the stay's detail. A re-run GitHub refuses is not retried, and the stay's limit and default
(retry, then the decision with action rerun-checks) apply as before. A head with a check that
genuinely failed beside a cancelled one is red as before, on the failed one, and nothing is
re-run. A failed run is never re-run, but for one exception below.

sy-hiccups-infra-steps (split from sy-hiccups-not-person CASE 12): a required check whose only
failed steps are GitHub infrastructure steps (actions/upload-artifact, actions/checkout, cache or
setup actions) is re-run as a cancelled one is, on the same ledger, limits and refusal handling,
but only when GitHub's evidence proves the failed attempt ran the change's own workflow file and
every test and build step really succeeded. A continue-on-error test step reporting success, or
evidence that cannot be read, leaves the check red as before.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from typing import Any

import psycopg

from sortyard.kernel.item import LIMIT_STATUS
from sortyard.kernel.states import load, shipped_text
from sortyard.kernel.store import StoredReruns
from sortyard.lane.github import (
    INFRA,
    RERUNS,
    RERUNS_PER_HEAD,
    CiAdapter,
    MemoryReruns,
    Observation,
    Reruns,
)
from sortyard.services.check_output import CheckOutput
from tests.fake_github import APP_ID, DROP, PEM, Fault
from tests.pg import migrated_database, requires_postgres
from tests.test_item_workflow import Fakes, kernel, until
from tests.test_lane_github import TENANT, World, world
from tests.test_red_carries_failure import Looks

TABLE = load(shipped_text())
RERUN = "actions/re-run-job-for-workflow-run"
ASKED = "cancelled: re-run requested"
TEN = timedelta(minutes=10)
LINT = b"src/app.py:1:1: F401 'os' imported but unused\nFound 1 error.\n"


@dataclass
class Saved(Looks):
    """The stay's saved detail as a store keeps it (`count_in_stay`) and reads it back with the
    stay: merged into the detail of each later call of the same stay (item, dispatch)."""

    def read(self, call: Mapping[str, Any]) -> dict[str, Any]:
        mine = {
            key: value
            for (item, dispatch, key), value in self.saved.items()
            if (item, dispatch) == (str(call["item"]), int(call["dispatch"]))
        }
        return {**(call.get("detail") or {}), **mine}


@dataclass
class OnGitHub(Fakes):
    """Scripted owners, but the CI states are owned by the CI adapter against the fake GitHub;
    `before` runs before each of its looks, in order (GitHub moving between looks)."""

    ci: CiAdapter | None = None
    saved: Saved = field(default_factory=Saved)
    before: list[Callable[[], None]] = field(default_factory=list)
    looks: list[Observation] = field(default_factory=list)

    def owner(self, call: Mapping[str, Any]) -> Any:
        if self.ci is None or call["state"] not in ("checking", "checking-after-fix"):
            return super().owner(call)
        self.calls.append(call)
        if self.before:
            self.before.pop(0)()
        seen = self.ci.observe({**call, "detail": self.saved.read(call)})
        self.looks.append(seen)
        return seen.reply()


def look(ci: CiAdapter, saved: Saved, *, dispatch: int = 4) -> Observation:
    stay = {"outcomes": sorted(TABLE.states["checking"].next)}
    call = {"tenant": TENANT, "item": "ITEM-1", "state": "checking", "dispatch": dispatch}
    return ci.observe({**call, "cause": "outcome", "detail": saved.read({**call, "detail": stay})})


@contextmanager
def cancelled(
    *more: tuple[str, str | None], reruns: Reruns | None = None
) -> Iterator[tuple[World, CiAdapter, Saved, str]]:
    """A pull request whose base requires `test` (and the names of `more`), with `test`'s
    latest run cancelled and each of `more` concluded as it says (None: queued); the App may
    write Actions. The CI adapter keeps its re-runs in `reruns` (in memory when None)."""
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "write"
        w.fake.protect(w.repo, "main", ["test", *(name for name, _ in more)])
        head = w.open().head
        w.fake.check(w.repo, head, "test", "cancelled")
        for name, conclusion in more:
            w.fake.check(w.repo, head, name, conclusion, queued=conclusion is None)
        saved = Saved()
        # The CI provider reads operational: a look at the limit reads the head.
        ci = CiAdapter(w.port, w.target_of, lambda: False, count=saved.count, reruns=reruns)
        yield w, ci, saved, head


def run_id(w: World, head: str, name: str = "test") -> int:
    return int(next(run["id"] for run in w.repo.runs[head] if run["name"] == name))


def rerun_paths(w: World) -> list[str]:
    return [seen.path for seen in w.fake.seen(RERUN)]


def test_case_1_a_cancelled_required_check_is_re_run_once_and_the_look_waits() -> None:
    with cancelled() as (w, ci, saved, head):
        first = run_id(w, head)
        seen = look(ci, saved)
        assert seen.outcome is None  # not red: no fix is sent
        assert seen.detail["waiting"] == ASKED
        assert rerun_paths(w) == [f"/repos/{w.repo.full_name}/actions/jobs/{first}/rerun"]
        assert w.repo.reruns == [first]
        assert seen.detail["cancelled"] == ["test"] and seen.detail["rerun"] == [first]
        # The re-run ids are kept in the stay's detail.
        kept = seen.detail[RERUNS]
        assert kept["head"] == head and str(first) in kept["said"]
        assert saved.saved[("ITEM-1", 4, RERUNS)]["said"] == kept["said"]


def test_case_2_the_re_run_passes_and_the_item_goes_on_to_reviewing_with_no_fix() -> None:
    with cancelled() as (w, ci, saved, head):
        ran: list[int] = []

        def passes() -> None:  # the re-run (queued now) completes green
            ran.append(run_id(w, head))
            w.fake.check(w.repo, head, "test", "success")

        fakes = OnGitHub(ci=ci, saved=saved, before=[lambda: None, passes])

        async def scenario() -> None:
            async with kernel(fakes, TABLE) as k:
                identifier = await k.start(table=TABLE)
                await k.idle_in(identifier, "checking")
                assert fakes.looks[-1].detail["waiting"] == ASKED
                await k.clock.advance(TEN)  # the next look
                await until(
                    lambda: asyncio.sleep(0, fakes.states()),
                    lambda states: "reviewing" in states,
                    "reviewing",
                )

        asyncio.run(scenario())
        states = fakes.states()
        assert states[states.index("checking") + 1] == "reviewing"
        assert fakes.looks[-1].outcome == "green"
        assert [c["cause"] for c in fakes.calls_for("checking")] == ["outcome", LIMIT_STATUS]
        # No fix Job was made, and GitHub was asked one re-run.
        assert not fakes.calls_for("fixing-checks") and not fakes.calls_for("fixing")
        assert len(w.repo.reruns) == 1 and len(ran) == 1 and ran[0] != w.repo.reruns[0]


def test_case_3_a_run_looked_at_again_while_its_re_run_is_queued_is_not_re_run_again() -> None:
    with cancelled() as (w, ci, saved, head):
        w.fake.slow_reruns = True  # GitHub still lists the cancelled run after taking its re-run
        first = run_id(w, head)
        assert look(ci, saved).detail["waiting"] == ASKED
        again = look(ci, saved)
        assert again.outcome is None and again.detail["waiting"] == ASKED
        assert w.repo.reruns == [first] and len(rerun_paths(w)) == 1
        # Listed now, queued: pending, and still one re-run.
        w.fake.rerun_listed(w.repo)
        queued = look(ci, saved)
        assert queued.outcome is None and queued.detail["waiting"] == "checks pending"
        assert len(rerun_paths(w)) == 1


def test_case_4_a_check_cancelled_three_times_is_not_re_run_a_third_time() -> None:
    with cancelled() as (w, ci, saved, head):
        ids: list[int] = []

        def cancel_again() -> None:  # the latest re-run is cancelled too
            w.fake.check(w.repo, head, "test", "cancelled")
            ids.append(run_id(w, head))

        ids.append(run_id(w, head))
        fakes = OnGitHub(
            ci=ci,
            saved=saved,
            # The dispatch; at the limit, cancelled again; the retry's dispatch (the re-run
            # queued); at its limit, cancelled a third time.
            before=[lambda: None, cancel_again, lambda: None, cancel_again],
        )

        async def scenario() -> None:
            async with kernel(fakes, TABLE) as k:
                identifier = await k.start(table=TABLE)
                await k.idle_in(identifier, "checking")
                await k.clock.advance(TEN)
                await until(
                    lambda: asyncio.sleep(0, fakes.calls_for("checking")),
                    lambda calls: len(calls) >= 3,
                    "the retry's dispatch",
                )
                await k.idle_in(identifier, "checking")
                await k.clock.advance(TEN)
                await until(
                    lambda: asyncio.sleep(0, fakes.states()),
                    lambda states: "decision" in states,
                    "the decision",
                )

        asyncio.run(scenario())
        # Re-run twice (the first and the second cancelled run), never a third time.
        assert w.repo.reruns == ids[:2] and len(rerun_paths(w)) == 2 and len(ids) == 3
        last = fakes.looks[-1]
        assert last.outcome is None and "not re-run again" in last.detail["waiting"]
        assert all(seen.outcome is None for seen in fakes.looks)  # never red
        # The stay's default: retried once, then the decision with action rerun-checks.
        limits = [e for e in fakes.events if e["cause"] == "limit"]
        assert [e["state"] for e in limits] == ["checking", "decision"]
        assert limits[-1]["action"] == "rerun-checks"
        assert not fakes.calls_for("fixing-checks")


def test_case_5_a_cancelled_check_beside_a_failed_one_is_red_on_the_failed_one() -> None:
    with cancelled(("lint", "failure")) as (w, ci, saved, _):
        seen = look(ci, saved)
        # Red as before: the branch is brought up to date from its base first.
        assert seen.outcome is None and seen.detail["waiting"].startswith("red")
        assert seen.detail["failed"] == ["lint"]
        assert rerun_paths(w) == [] and w.repo.reruns == []
        # Up to date and red again: the answer is red, on lint, and still nothing is re-run.
        pull = w.repo.pull_of("sortyard/ITEM-1")
        w.fake.land(w.repo, pull)
        w.fake.check(w.repo, pull.head, "test", "cancelled")
        said = {"title": "lint", "summary": "1 error"}
        w.fake.check(w.repo, pull.head, "lint", "failure", output=said, log=LINT)
        w.fake.push(w.repo, "main", parents=[w.repo.refs["refs/heads/main"]])
        w.fake.fail_next(Fault(422), operation="pulls/update-branch")
        red = look(ci, saved)
        assert red.outcome == "red" and red.detail["failed"] == ["lint"]
        assert red.detail["finding"] == "checks failed: lint"
        assert rerun_paths(w) == [] and w.repo.reruns == []


def test_case_6_a_re_run_github_refuses_is_named_and_not_retried() -> None:
    with cancelled() as (w, ci, saved, _):
        w.fake.fail_next(
            Fault(403, message="Resource not accessible by integration"), operation=RERUN
        )
        seen = look(ci, saved)  # nothing raises
        assert seen.outcome is None
        why = seen.detail["waiting"]
        assert why.startswith("cancelled: GitHub refused the re-run of test")
        assert "403" in why and "not retried" in why
        assert w.repo.reruns == [] and len(rerun_paths(w)) == 1
        # Not asked again, and never red.
        again = look(ci, saved)
        assert again.outcome is None and "refused" in again.detail["waiting"]
        assert len(rerun_paths(w)) == 1
        # An App with no Actions write: no token to re-run with; the look waits, nothing raises.
    with cancelled() as (w, ci, saved, _):
        w.fake.granted["walwarden"]["actions"] = "read"
        seen = look(ci, saved)
        assert seen.outcome is None and "no token to re-run" in seen.detail["waiting"]
        assert rerun_paths(w) == []


# The re-run ledger holds across looks at once, lost answers, a retried stay (a new dispatch whose
# detail starts empty), a kernel restart, and every check of the head together (findings
# duplicate-rerun-post, rerun-history-lost-on-restart, rerun-cap-per-check of round 1).


def test_looks_at_once_ask_one_re_run_of_a_run() -> None:
    """The observer's look and the checking limit's look of the same stay overlap: the second
    starts while the first is asking GitHub; GitHub is asked once."""
    with cancelled() as (w, ci, saved, head):
        w.fake.slow_reruns = True
        first, inner = run_id(w, head), list[Observation]()
        asking = w.port.rerun_job

        def overlapping(token: Any, repository: str, run: int) -> None:
            if not inner:  # the other look, while this one's POST is in flight
                thread = threading.Thread(target=lambda: inner.append(look(ci, saved)))
                thread.start()
                thread.join()
            asking(token, repository, run)

        w.port.rerun_job = overlapping  # type: ignore[method-assign,assignment]
        outer = look(ci, saved)
        assert outer.detail["waiting"] == ASKED and inner[0].outcome is None
        assert "not asked again" in inner[0].detail["waiting"]
        assert w.repo.reruns == [first] and len(rerun_paths(w)) == 1


def test_a_re_run_whose_answer_is_lost_is_not_asked_again() -> None:
    with cancelled() as (w, ci, saved, _):
        w.fake.fail_next(DROP, operation=RERUN)
        seen = look(ci, saved)  # nothing raises, never red
        assert seen.outcome is None and "not asked again" in seen.detail["waiting"]
        again = look(ci, saved)
        assert again.outcome is None and "not asked again" in again.detail["waiting"]
        assert len(rerun_paths(w)) == 1


def cancelled_twice_then_restarted(reruns: Callable[[], Reruns]) -> None:
    """Two re-runs in the first stay; then a new CI adapter (a kernel restart, its ledger read
    anew) looks in the retried stay (a new dispatch, empty detail): no third re-run."""
    with cancelled(reruns=reruns()) as (w, ci, saved, head):
        ids = [run_id(w, head)]
        assert look(ci, saved).detail["waiting"] == ASKED
        w.fake.check(w.repo, head, "test", "cancelled")
        ids.append(run_id(w, head))
        assert look(ci, saved).detail["waiting"] == ASKED
        w.fake.check(w.repo, head, "test", "cancelled")
        restarted = CiAdapter(w.port, w.target_of, lambda: False, reruns=reruns())
        seen = look(restarted, Saved(), dispatch=5)
        assert seen.outcome is None and "not re-run again" in seen.detail["waiting"]
        assert w.repo.reruns == ids and len(rerun_paths(w)) == 2


def test_a_retried_stay_after_a_restart_does_not_re_run_a_third_time() -> None:
    shared = MemoryReruns()  # what a store keeps across the restart
    cancelled_twice_then_restarted(lambda: shared)


@contextmanager
def database() -> Iterator[Callable[[], psycopg.Connection[Any]]]:
    """A migrated database (with 0043's ledger): how to connect to it."""
    for db in migrated_database():
        yield partial(psycopg.connect, dbname=db.name, autocommit=True)


@requires_postgres
def test_a_retried_stay_after_a_restart_does_not_re_run_a_third_time_on_postgres() -> None:
    with database() as connect:
        cancelled_twice_then_restarted(lambda: StoredReruns(connect))


@requires_postgres
def test_looks_at_once_on_postgres_claim_a_run_once_and_a_head_twice() -> None:
    with database() as connect:
        claims: list[tuple[int, str]] = []

        def claim(run: int) -> None:
            claims.append((run, StoredReruns(connect).claim("o/r", "abc", run, "test", 2)))

        threads = [threading.Thread(target=claim, args=(run,)) for run in (1, 1, 2, 2, 3, 4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        won = [run for run, said in claims if said == "claimed"]
        assert len(won) == 2 and len(set(won)) == 2  # a run once, the head twice
        kept = StoredReruns(connect).kept("o/r", "abc")
        assert sorted(kept) == sorted(won)
        StoredReruns(connect).settle("o/r", won[0], "refused")
        assert StoredReruns(connect).kept("o/r", "abc")[won[0]] == ("test", "refused")
        # A claim outlives every look: asked again, the run is taken.
        assert StoredReruns(connect).claim("o/r", "abc", won[1], "test", 2) == "taken"


def test_a_head_is_re_run_twice_whichever_checks_were_cancelled() -> None:
    """`test` cancelled twice while `lint` is queued, then `lint` cancelled after `test` passed:
    the third cancelled run is not re-run, and the look waits for the stay's default."""
    with cancelled(("lint", None)) as (w, ci, saved, head):
        assert look(ci, saved).detail["waiting"] == ASKED
        w.fake.check(w.repo, head, "test", "cancelled")
        assert look(ci, saved).detail["waiting"] == ASKED
        w.fake.check(w.repo, head, "test", "success")
        w.fake.check(w.repo, head, "lint", "cancelled")
        seen = look(ci, saved)
        assert seen.outcome is None and "not re-run again" in seen.detail["waiting"]
        assert len(w.repo.reruns) == 2 and len(rerun_paths(w)) == 2


# sy-hiccups-infra-steps: a check that failed only at GitHub infrastructure steps.

INFRA_ASKED = "infrastructure: re-run requested"
CI_FILE = ".github/workflows/ci.yml"
WORKFLOW = b"""name: CI
on: push
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Tests
        run: pytest -q
      - run: python -m build
      - uses: actions/upload-artifact@v4
        with:
          name: dist
          path: dist
"""
# As GitHub reported rove-1755 run 49402073780: every test and build step passed, the upload not.
STEPS = (
    ("Set up job", "success"),
    ("Run actions/checkout@v4", "success"),
    ("Run actions/setup-python@v5", "success"),
    ("Tests", "success"),
    ("Run python -m build", "success"),
    ("Run actions/upload-artifact@v4", "failure"),
    ("Post Run actions/checkout@v4", "success"),
    ("Complete job", "success"),
)
UPLOAD = b"===== 12 passed in 3.1s =====\nError: Failed to CreateArtifact: Unable to make request\n"


@contextmanager
def infra_failed(
    workflow: bytes | None = WORKFLOW,
    *,
    event: str = "push",
    on_head: bool = True,
    reruns: Reruns | None = None,
    path: str = CI_FILE,
    connect: Callable[..., psycopg.Connection[Any]] | None = None,
) -> Iterator[tuple[World, CiAdapter, Saved, str, Callable[..., int]]]:
    """A pull request whose base requires `test`, whose latest run failed at the upload step
    only (`STEPS`). Its workflow run (`event`; on the pull request's head unless not `on_head`)
    read `CI_FILE`, which GitHub serves at the head as `workflow` (None: not there). The last of
    the five is how another failed attempt of the same run is reported (its new job's id). A push
    run reads the workflow file at the commit it ran on; a pull_request run reads it from a merge
    with the base that GitHub's replies do not name. GitHub names the run's file as `path` (which
    may carry the ref after an `@`); the port keeps its reads in the database `connect` reaches."""
    with world() as w:
        if connect is not None:
            port = CheckOutput(
                APP_ID, PEM, base_url=w.port._base, connect=connect, sleep=lambda seconds: None
            )
            w = dataclasses.replace(w, port=port)
        w.fake.granted["walwarden"]["actions"] = "write"
        w.fake.protect(w.repo, "main", ["test"])
        pull = w.open()
        head = pull.head
        found = w.fake.workflow(w.repo, CI_FILE, name="CI")
        ran_on = head if on_head else w.repo.refs["refs/heads/main"]
        run = w.fake.workflow_run(
            w.repo, found, "failure", event=event, branch=pull.branch, head=ran_on
        )
        next(each for each in w.repo.actions if each["id"] == run)["workflow"]["path"] = path
        if workflow is not None:
            w.repo.texts[(head, CI_FILE)] = workflow

        def fails(steps: Sequence[tuple[str, str | None]] = STEPS) -> int:
            w.fake.check(w.repo, head, "test", "failure", log=UPLOAD, steps=steps, workflow_run=run)
            return run_id(w, head)

        fails()
        saved = Saved()
        ci = CiAdapter(w.port, w.target_of, lambda: False, count=saved.count, reruns=reruns)
        yield w, ci, saved, head, fails


def red_as_today(w: World, ci: CiAdapter, saved: Saved) -> Observation:
    """The look of a red head brought up to date already (GitHub refuses the update): red."""
    w.fake.fail_next(Fault(422), operation="pulls/update-branch")
    seen = look(ci, saved)
    assert seen.outcome == "red" and seen.detail["failed"] == ["test"]
    assert seen.detail["finding"] == "checks failed: test" and INFRA not in seen.detail
    assert rerun_paths(w) == [] and w.repo.reruns == []
    return seen


def test_infra_case_1_a_check_failed_only_at_an_upload_step_is_re_run_once_and_waits() -> None:
    with infra_failed() as (w, ci, saved, head, fails):
        w.fake.slow_reruns = True
        first = run_id(w, head)
        seen = look(ci, saved)
        # Not red, no fix and no person: one re-run of the failed job, and the look waits.
        assert seen.outcome is None and seen.detail["waiting"] == INFRA_ASKED
        assert rerun_paths(w) == [f"/repos/{w.repo.full_name}/actions/jobs/{first}/rerun"]
        assert seen.detail["rerun"] == [first] and seen.detail["cancelled"] == []
        assert "Run actions/upload-artifact@v4" in seen.detail[INFRA]["test"]
        assert str(first) in seen.detail[RERUNS]["said"]
        # Looked at again while GitHub still lists the failed run: not asked again.
        again = look(ci, saved)
        assert again.outcome is None and again.detail["waiting"] == INFRA_ASKED
        assert w.repo.reruns == [first] and len(rerun_paths(w)) == 1
        # The head's re-runs are the cancelled re-run's: at most RERUNS_PER_HEAD, then none.
        w.fake.rerun_listed(w.repo)
        ids = [first]
        for _ in range(RERUNS_PER_HEAD):
            ids.append(fails())
            seen = look(ci, saved)
            w.fake.rerun_listed(w.repo)
        assert w.repo.reruns == ids[:RERUNS_PER_HEAD] and len(ids) == RERUNS_PER_HEAD + 1
        assert seen.outcome is None and "not re-run again" in seen.detail["waiting"]
        assert seen.detail["waiting"].startswith("infrastructure: ")


def test_infra_case_1_a_re_run_github_refuses_is_named_and_not_retried() -> None:
    with infra_failed() as (w, ci, saved, _, _):
        w.fake.fail_next(
            Fault(403, message="Resource not accessible by integration"), operation=RERUN
        )
        seen = look(ci, saved)
        assert seen.outcome is None
        why = seen.detail["waiting"]
        assert why.startswith("infrastructure: GitHub refused the re-run of test")
        assert "not retried" in why and w.repo.reruns == []
        again = look(ci, saved)
        assert again.outcome is None and "refused" in again.detail["waiting"]
        assert len(rerun_paths(w)) == 1


def test_infra_case_1_the_re_run_passes_and_the_item_goes_on_to_reviewing_with_no_fix() -> None:
    with infra_failed() as (w, ci, saved, head, _):

        def passes() -> None:  # the re-run (queued now) completes green
            w.fake.check(w.repo, head, "test", "success")

        fakes = OnGitHub(ci=ci, saved=saved, before=[lambda: None, passes])

        async def scenario() -> None:
            async with kernel(fakes, TABLE) as k:
                identifier = await k.start(table=TABLE)
                await k.idle_in(identifier, "checking")
                assert fakes.looks[-1].detail["waiting"] == INFRA_ASKED
                await k.clock.advance(TEN)
                await until(
                    lambda: asyncio.sleep(0, fakes.states()),
                    lambda states: "reviewing" in states,
                    "reviewing",
                )

        asyncio.run(scenario())
        states = fakes.states()
        assert states[states.index("checking") + 1] == "reviewing"
        assert not fakes.calls_for("fixing-checks") and not fakes.calls_for("fixing")
        assert len(w.repo.reruns) == 1


def test_infra_case_2_a_continue_on_error_test_step_reporting_success_is_red() -> None:
    lenient = WORKFLOW.replace(
        b"        run: pytest -q\n", b"        run: pytest -q\n        continue-on-error: true\n"
    )
    assert lenient != WORKFLOW
    with infra_failed(lenient) as (w, ci, saved, _, _):
        red_as_today(w, ci, saved)


def test_infra_case_3_evidence_for_the_workflow_revision_not_read_is_red() -> None:
    # The workflow file cannot be read at the head the attempt ran on.
    with infra_failed(None) as (w, ci, saved, _, _):
        red_as_today(w, ci, saved)
        assert w.fake.seen("repos/get-content")  # asked for, and GitHub had none
    # GitHub fails the read of the file.
    with infra_failed() as (w, ci, saved, _, _):
        w.fake.fail_next(Fault(404), operation="repos/get-content")
        red_as_today(w, ci, saved)
    # The attempt's workflow run is not of the change's head, or read the base's workflow file.
    with infra_failed(on_head=False) as (w, ci, saved, _, _):
        red_as_today(w, ci, saved)
    with infra_failed(event="pull_request_target") as (w, ci, saved, _, _):
        red_as_today(w, ci, saved)
    # A pull_request run on the head read the workflow file from GitHub's merge of the head with
    # the base then, which no reply names: the base may have changed a test step's
    # continue-on-error, so the file at the head is no evidence of what ran.
    with infra_failed(event="pull_request") as (w, ci, saved, _, _):
        red_as_today(w, ci, saved)


def test_infra_case_3_evidence_unavailable_is_read_once_and_leaves_the_red_look_its_time() -> None:
    # The job's own workflow run is read directly: no listing of every workflow and its runs.
    # A read GitHub fails is not tried again (the red look after it keeps its step's time),
    # and the check is red as today, with its output read.
    for operation in ("actions/get-workflow-run", "repos/get-content"):
        with infra_failed() as (w, ci, saved, _, _):
            w.fake.fail_next(Fault(503), Fault(503), operation=operation)
            seen = red_as_today(w, ci, saved)
            # The infra look's reads come before the red look reads the check's output; the
            # comparison with the base after it reads workflow runs of its own (what workflow
            # each check ran: `workflow_of`), which may take the second fault.
            ops = [request.operation for request in w.fake.requests]
            infra = ops[: ops.index("actions/download-job-logs-for-workflow-run")]
            assert infra.count(operation) == 1, operation
            if operation == "repos/get-content":
                assert len(w.fake.seen(operation)) == 1 and w.fake.faulted() == 1, operation
            assert not w.fake.seen("actions/list-repo-workflows")
            assert not w.fake.seen("actions/list-workflow-runs")
            (said,) = seen.detail["output"]["checks"]
            assert "12 passed" in said["log"]
    # The job's read fails: the red look reads it again for the check's output.
    with infra_failed() as (w, ci, saved, _, _):
        w.fake.fail_next(Fault(503), operation="actions/get-job-for-workflow-run")
        seen = red_as_today(w, ci, saved)
        ops = [request.operation for request in w.fake.requests]
        infra = ops[: ops.index("actions/download-job-logs-for-workflow-run")]
        assert "actions/get-workflow-run" not in infra
        (said,) = seen.detail["output"]["checks"]
        assert "12 passed" in said["log"]
    with infra_failed() as (w, ci, saved, _, _):
        w.fake.fail_next(DROP, DROP, operation="actions/get-workflow-run")
        red_as_today(w, ci, saved)
        ops = [request.operation for request in w.fake.requests]
        infra = ops[: ops.index("actions/download-job-logs-for-workflow-run")]
        assert infra.count("actions/get-workflow-run") == 1


# What ran in the job GitHub reported cannot be told from the workflow file: red as today.
LENIENT_TESTS = b"""      - name: Tests
        run: pytest -q
        continue-on-error: true
"""
NOT_PROVEN = {
    # A job keyed test but named otherwise is not the job GitHub reported as test; the one that
    # may be (its name an expression over its matrix) had a test step that may fail and pass.
    "another job keyed test": WORKFLOW.replace(
        b"  test:\n    runs-on", b"  test:\n    name: Lint\n    runs-on"
    )
    + b"""  unit:
    name: ${{ matrix.suite }}
    strategy:
      matrix:
        suite: [test]
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
"""
    + LENIENT_TESTS,
    # A matrix job whose name GitHub completes with its values may be the one reported.
    "a matrix job of the name": WORKFLOW
    + b"""  lint:
    name: test
    strategy:
      matrix:
        python: ["3.12"]
    runs-on: ubuntu-latest
    steps:
"""
    + LENIENT_TESTS,
    # A composite (or any non-infrastructure) action reports its own success only: a test step
    # inside it with continue-on-error is not seen.
    "a composite action": WORKFLOW.replace(
        b"      - name: Tests\n        run: pytest -q\n",
        b"      - name: Tests\n        uses: ./.github/actions/tests\n",
    ),
    "a third-party action": WORKFLOW.replace(
        b"      - name: Tests\n        run: pytest -q\n",
        b"      - name: Tests\n        uses: example/pytest-action@v1\n",
    ),
}


def test_infra_case_2_test_steps_whose_outcome_is_not_established_are_red() -> None:
    for why, workflow in NOT_PROVEN.items():
        assert workflow != WORKFLOW, why
        with infra_failed(workflow) as (w, ci, saved, _, _):
            red_as_today(w, ci, saved)
            assert w.fake.seen("repos/get-content"), why


def test_infra_case_3_an_infrastructure_step_with_no_failure_reported_is_red() -> None:
    # The upload step GitHub reports with no conclusion (or another than failure) is no
    # evidence that it failed: the job's failure is unexplained, and the check is red as today.
    for conclusion in (None, "cancelled", "neutral", "timed_out"):
        with infra_failed() as (w, ci, saved, _, fails):
            upload = "Run actions/upload-artifact@v4"
            fails([(n, conclusion if n == upload else c) for n, c in STEPS])
            red_as_today(w, ci, saved)
    # A test step that failed beside the upload: red as today, nothing re-run.
    with infra_failed() as (w, ci, saved, _, fails):
        fails([(n, "failure" if n == "Tests" else c) for n, c in STEPS])
        red_as_today(w, ci, saved)


# sy-hiccups-infra-steps finding 0 (run 22): the workflow that ran, read faithfully, in time.


def test_finding_case_1_a_run_path_with_its_ref_reads_the_file_at_the_runs_head() -> None:
    # GitHub names a run's file with the ref it was read at: the file asked for is the file at
    # the run's head, never a literal `...@main` path, and the hiccup is proven from it.
    with infra_failed(path=CI_FILE + "@main") as (w, ci, saved, head, _):
        seen = look(ci, saved)
        assert seen.outcome is None and seen.detail["waiting"] == INFRA_ASKED
        (read,) = w.fake.seen("repos/get-content")
        assert read.path == f"/repos/{w.repo.full_name}/contents/{CI_FILE}"
        assert read.query == {"ref": head}
    # A file whose own name holds an `@` (and no ref after it) is that file.
    literal = ".github/workflows/ci@nightly.yml"
    with infra_failed(path=literal) as (w, ci, saved, head, _):
        w.repo.texts[(head, literal)] = WORKFLOW
        seen = look(ci, saved)
        assert seen.outcome is None and seen.detail["waiting"] == INFRA_ASKED
        (read,) = w.fake.seen("repos/get-content")
        assert read.path == f"/repos/{w.repo.full_name}/contents/{literal}"


def test_finding_case_1_a_run_path_that_could_name_two_files_is_red() -> None:
    # `ci.yml@release.yml` is the file of that name, or `ci.yml` read at the ref `release.yml`:
    # with both files there, which one ran is not known, so the check stays red, and neither is
    # read as the one that ran.
    ambiguous = CI_FILE + "@release.yml"
    with infra_failed(path=ambiguous) as (w, ci, saved, head, _):
        w.repo.texts[(head, ambiguous)] = WORKFLOW
        red_as_today(w, ci, saved)
        assert not w.fake.seen("repos/get-content")


# YAML 1.1 reads the job ids `on` and `yes` (and `no`, `off`) as booleans, both `True`: one job
# of the two would hide the other. As GitHub reads it, each is the job it is written as.
BOOLEAN_IDS = WORKFLOW.replace(
    b"jobs:\n  test:\n    runs-on",
    b"""jobs:
  on:
    name: test
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
"""
    + LENIENT_TESTS
    + b"""  yes:
    name: test
    runs-on""",
)


def test_finding_case_2_job_ids_yes_and_on_are_kept_as_written_so_none_is_hidden() -> None:
    assert BOOLEAN_IDS.count(b"name: test\n") == 2
    with infra_failed(BOOLEAN_IDS) as (w, ci, saved, _, _):
        red_as_today(w, ci, saved)
        assert w.fake.seen("repos/get-content")
    # A file with a key twice does not parse as GitHub reads it: red as today.
    twice = (
        WORKFLOW
        + b"""  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
"""
    )
    with infra_failed(twice) as (w, ci, saved, _, _):
        red_as_today(w, ci, saved)


class Stall:
    """A TCP relay to the test's Postgres that relays everything until the client sends a
    statement naming sortyard.check_run_read; from then on that connection gets no reply (the
    statement is not passed on), as an established connection whose server stops answering.
    `spans` holds each connection's (opened, closed by the client) monotonic times. Every
    connection is closed `release` seconds in, past the owner step, so a client that waits on a
    stalled reply ends (failing) rather than waiting for ever."""

    def __init__(self, release: float = 70.0) -> None:
        self._release = threading.Timer(release, self.close)
        self._release.daemon = True
        self._release.start()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.spans: list[list[float]] = []
        self._sockets: list[socket.socket] = []
        self._done = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self._done.is_set():
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            server = socket.create_connection(
                (os.environ.get("PGHOST", "localhost"), int(os.environ.get("PGPORT", "5432")))
            )
            self._sockets += [client, server]
            span = [time.monotonic(), float("inf")]
            self.spans.append(span)
            stalled = threading.Event()
            threading.Thread(target=self._up, args=(client, server, stalled, span)).start()
            threading.Thread(target=self._down, args=(server, client, stalled)).start()

    def _up(
        self,
        client: socket.socket,
        server: socket.socket,
        stalled: threading.Event,
        span: list[float],
    ) -> None:
        try:
            while data := client.recv(65536):
                if b"check_run_read" in data:
                    stalled.set()
                if not stalled.is_set():
                    server.sendall(data)
        except OSError:
            pass
        span[1] = time.monotonic()  # the client closed it (or the relay ended)

    def _down(self, server: socket.socket, client: socket.socket, stalled: threading.Event) -> None:
        try:
            while data := server.recv(65536):
                if not stalled.is_set():
                    client.sendall(data)
        except OSError:
            pass

    def close(self) -> None:
        self._release.cancel()
        self._done.set()
        for each in [self._listener, *self._sockets]:
            with suppress(OSError):
                each.shutdown(socket.SHUT_RDWR)
            each.close()


@requires_postgres
def test_finding_case_3_a_kept_read_lookup_stalled_near_the_cutoff_still_leaves_red_its_log() -> (
    None
):
    # The database stops answering every statement on sortyard.check_run_read (the connection
    # stays up), and the evidence's lookup of it begins near the evidence cutoff (10 s after the
    # look began: its 20 s less the name lookup's 10 s), its token minted late. The lookup ends
    # by the cutoff, not a fresh few seconds after it; the evidence is none; the red look after
    # it waits its own few seconds for the kept read and its write, and still reports red, with
    # the log, well within the owner step.
    with database() as direct:
        stall = Stall()

        def connect(**settings: Any) -> psycopg.Connection[Any]:
            return direct(host="127.0.0.1", port=stall.port, **settings)  # type: ignore[call-arg]

        try:
            with infra_failed(connect=connect) as (w, ci, saved, _, _):
                began = time.monotonic()

                def late(seen: Any) -> None:
                    asked = (seen.body or {}).get("permissions") or {}
                    if seen.operation.endswith("create-installation-access-token") and (
                        asked.get("contents") == "read"
                    ):
                        time.sleep(max(0.0, began + 7.6 - time.monotonic()))

                w.fake.arriving = late
                w.fake.fail_next(Fault(422), operation="pulls/update-branch")
                seen = look(ci, saved)
                spent = time.monotonic() - began
                cutoff = began + 10
        finally:
            stall.close()
    assert seen.outcome == "red" and seen.detail["failed"] == ["test"]
    assert not w.fake.seen(RERUN)
    (said,) = seen.detail["output"]["checks"]
    assert "12 passed" in said["log"]
    # The evidence's lookup began before the cutoff and ended by it (a little slack for the
    # relay seeing the close): no connection was held across the cutoff.
    assert stall.spans, "the lookup reached the database"
    for opened, closed in stall.spans:
        assert not (opened < cutoff and closed > cutoff + 0.5), (opened - began, closed - began)
    assert spent < 25, spent


def test_finding_case_3_a_workflow_parsed_past_the_cutoff_is_no_evidence() -> None:
    # A workflow large enough to take seconds to parse, received just before the evidence cutoff:
    # its parse ends at the cutoff and the evidence is none, so no re-run is asked for on late
    # evidence, and the check is red as before.
    padded = WORKFLOW.replace(
        b"jobs:\n",
        b"env:\n" + b"".join(b"  K%d: value %d\n" % (n, n) for n in range(30_000)) + b"jobs:\n",
    )
    assert len(padded) < 1_000_000
    with infra_failed(padded) as (w, ci, saved, _, _):
        began = time.monotonic()

        def late(seen: Any) -> None:
            if seen.operation == "repos/get-content":
                time.sleep(max(0.0, began + 9.7 - time.monotonic()))

        w.fake.arriving = late
        red_as_today(w, ci, saved)
        assert w.fake.seen("repos/get-content")
        assert time.monotonic() - began < 50


# sy-hung-ci-caught-in-an-hour: a run GitHub ended at its job's timeout-minutes is a cancelled run
# like any other (GitHub cannot be told apart from a person cancelling it at the same minute): it
# is re-run once, never sent to a fix as red.

TIMED = WORKFLOW.replace(
    b"    runs-on: ubuntu-latest\n", b"    runs-on: ubuntu-latest\n    timeout-minutes: 60\n"
)
HUNG = b"===== 40 passed =====\nError: The operation was canceled.\n"


@contextmanager
def ended_after(minutes: int, workflow: bytes = TIMED) -> Iterator[tuple[World, CiAdapter, Saved]]:
    """A pull request whose base requires `test`, whose latest run GitHub reports cancelled
    after `minutes`, its job's workflow file at the head being `workflow`."""
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "write"
        w.fake.protect(w.repo, "main", ["test"])
        pull = w.open()
        found = w.fake.workflow(w.repo, CI_FILE, name="CI")
        run = w.fake.workflow_run(
            w.repo, found, "cancelled", event="pull_request", branch=pull.branch, head=pull.head
        )
        w.repo.texts[(pull.head, CI_FILE)] = workflow
        w.fake.check(
            w.repo, pull.head, "test", "cancelled", log=HUNG, took=minutes * 60, workflow_run=run
        )
        saved = Saved()
        yield w, CiAdapter(w.port, w.target_of, lambda: False, count=saved.count), saved


def test_a_run_cancelled_at_or_before_its_job_timeout_is_re_run_once_never_red() -> None:
    for minutes, workflow in ((60, TIMED), (75, TIMED), (12, TIMED), (60, WORKFLOW)):
        with ended_after(minutes, workflow) as (w, ci, saved):
            w.fake.fail_next(Fault(422), operation="pulls/update-branch")  # already up to date
            seen = look(ci, saved)
            assert seen.outcome != "red", minutes
            assert seen.outcome is None and seen.detail["waiting"] == ASKED, minutes
            assert len(rerun_paths(w)) == 1, minutes
