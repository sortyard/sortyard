"""Acceptance (sy-hiccups-cancelled-rerun, owner intent I128 and its addendum): a cancelled check
is re-run, never read as a failure of the change.

Through the CI adapter against the strict fake GitHub: a head whose failed wanted checks' latest
runs were all cancelled is not red. Each such run is asked to re-run once (POST
/repos/{repo}/actions/jobs/{id}/rerun, a check run's id being its job's), a check at most twice on
a head, and the look waits with the reason `cancelled: re-run requested`, the re-run ids kept in
the stay's detail. A re-run GitHub refuses is not retried, and the stay's limit and default
(retry, then the decision with action rerun-checks) apply as before. A head with a check that
genuinely failed beside a cancelled one is red as before, on the failed one, and nothing is
re-run. A failed run is never re-run.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sortyard.kernel.item import LIMIT_STATUS
from sortyard.kernel.states import load, shipped_text
from sortyard.lane.github import RERUNS, CiAdapter, Observation
from tests.fake_github import Fault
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
def cancelled(*more: tuple[str, str]) -> Iterator[tuple[World, CiAdapter, Saved, str]]:
    """A pull request whose base requires `test` (and the names of `more`), with `test`'s
    latest run cancelled and each of `more` concluded as it says; the App may write Actions."""
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "write"
        w.fake.protect(w.repo, "main", ["test", *(name for name, _ in more)])
        head = w.open().head
        w.fake.check(w.repo, head, "test", "cancelled")
        for name, conclusion in more:
            w.fake.check(w.repo, head, name, conclusion)
        saved = Saved()
        # The CI provider reads operational: a look at the limit reads the head.
        ci = CiAdapter(w.port, w.target_of, lambda: False, count=saved.count)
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
