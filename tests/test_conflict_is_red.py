"""A fix pushed while the base moved under it leaves its pull request in conflict with the base.
GitHub starts no pull_request workflow for such a pull request, so no check run ever comes.

Seen on the sortyard lane on 12-08: sy-planning-stage-2's fix pushed onto a pull request that
main had moved under. checking-after-fix waited out its limit for a run that never started,
answered output-unavailable, and the item was escalated to a person. The CI adapter now answers
red at once. The shipped table sends that to the item's fix, and the fix's brief says to merge the
base.
"""

from __future__ import annotations

from sortyard.kernel.item import OUTPUT_UNAVAILABLE
from sortyard.kernel.states import shipped
from sortyard.lane.github import CONFLICTED, CiAdapter
from sortyard.lane.worker import Work, WorkerConfig, brief
from tests.test_lane_github import REPO, call, world


def test_a_pull_request_in_conflict_with_its_base_goes_to_a_fix_that_merges_the_base() -> None:
    table = shipped()
    for state, fix in (("checking-after-fix", "fixing"), ("checking", "fixing-checks")):
        takes = list(table.state(state).next)
        assert OUTPUT_UNAVAILABLE in takes  # the stay that used to wait out its limit
        with world() as w:
            w.checks = ("test",)
            ci = CiAdapter(w.port, w.target_of)
            pull = w.open()
            w.fake.push(w.repo, "main")
            pull.conflict = True  # main moved under the pushed head: GitHub runs no check
            stay = {**call("checking", outcomes=takes), "state": state}
            stay["owner"] = table.state(state).owner
            red = ci(stay)  # the first look, not the limit's
            assert red is not None and red["outcome"] == "red", red
            assert red["detail"]["finding"] == CONFLICTED + pull.head
            assert table.state(state).next["red"] == fix
            config = WorkerConfig(agents={m: ["agent"] for m in ("build", "fix", "review")})
            text = brief("fix", _work(), {**stay, "state": fix, "detail": red["detail"]}, config)[
                "text"
            ]
            assert "merge it into the work branch" in text and "conflict" in text

            # Once the base is merged and the new head is checked, it is an ordinary head.
            pull.conflict = False
            w.fake.check(w.repo, pull.head, "test")
            green = ci(stay)
            assert green is not None and green["outcome"] == "green"


def _work() -> Work:
    from types import SimpleNamespace

    declared = SimpleNamespace(workflow_files=False, checks=None)
    return Work(SimpleNamespace(repositories={REPO: declared}), REPO, {}, "main")  # type: ignore[arg-type]
