"""Acceptance (sy-red-on-base, plan C3, P8): a check red on the base too is not sent to a fixer.

A red head whose failed checks are red on the base head too, on the same tests, is red-on-base:
no fix round is dispatched, the item waits on the base going green (the need base-green), then
goes back to the checks, where the head is brought up to date and checked again. A fixer may
answer a failing check unrelated-failure: one decision carries the check's output and the
fixer's. No re-run (SY-DEC-040).
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sortyard.api.handlers import _served
from sortyard.kernel.item import RED_ON_BASE, UNRELATED, send_outcome
from sortyard.kernel.ledger import event_for
from sortyard.kernel.states import load, shipped_text
from sortyard.lane.github import BASE_GREEN, CiAdapter, base_green
from sortyard.lane.worker import FIX, UNRELATED_RULE, Work, WorkerConfig, brief, outcome_of
from sortyard.services import worker as entry
from tests.test_item_workflow import Fakes, kernel, stopped_or_merged
from tests.test_lane_github import LANE, REPO, TENANT, World
from tests.test_red_carries_failure import LOG, TEST, Looks, OnGitHub, world
from tests.worker_harness import agent_command, make_remote, remote_head, run_worker

TABLE = load(shipped_text())
H = "a" * 40
CALL = {"tenant": TENANT, "item": "ITEM-1", "state": "fixing-checks", "dispatch": 5, "attempt": 0}
OTHER = (
    b"===================== short test summary info =====================\n"
    b"FAILED tests/test_other.py::test_own - AssertionError: no\n"
    b"=============== 1 failed, 12 passed in 1.00s ===============\n"
)


@dataclass
class Waits(OnGitHub):
    """The CI states on the CI adapter, and the base-green wait on `base_green`, as the
    kernel service's need owner looks it up."""

    world: World | None = None

    def owner(self, call: Mapping[str, Any]) -> Any:
        detail = call.get("detail") or {}
        if call["state"].startswith("waiting") and detail.get("need") == BASE_GREEN:
            self.calls.append(call)
            assert self.world is not None
            green = base_green(self.world.port, self.world.target_of(TENANT, "ITEM-1"), detail)
            return {"outcome": "operational", "detail": {}} if green else None
        return super().owner(call)


def red_on_base(w: World, base_log: bytes = LOG) -> tuple[str, str]:
    w.fake.granted["walwarden"]["actions"] = "read"
    base = w.repo.refs["refs/heads/main"]
    said = {"title": "T", "summary": "S"}
    w.fake.check(w.repo, base, "test", "failure", output=said, log=base_log)
    head = w.open().head
    w.fake.check(w.repo, head, "test", "failure", output=said, log=LOG)
    return base, head


def test_red_on_base_waits_with_no_fix_round_and_resumes_when_the_base_is_green() -> None:
    with world() as w:
        base, head = red_on_base(w)
        ci = CiAdapter(w.port, w.target_of, lambda: False, count=Looks().count)
        fakes = Waits(ci=ci, world=w)

        async def scenario() -> Any:
            async with kernel(fakes, TABLE) as k:
                identifier = await k.start(table=TABLE)
                await k.idle_in(identifier, "waiting")
                # The base goes green: a new commit on main whose check passed.
                green = w.fake.push(w.repo, "main")
                w.fake.check(w.repo, green, "test", "success")
                detail = fakes.calls_for("waiting")[-1]["detail"]
                assert base_green(w.port, w.target_of(TENANT, "ITEM-1"), detail) is True
                await send_outcome(k.engine, identifier, state="waiting", outcome="operational")
                # Checked again: the red head is brought up to date from the green base.
                await k.idle_in(identifier, "checking")
                updated = w.repo.pull_of("sortyard/ITEM-1")
                assert updated.head != head and updated.updates == 1
                w.fake.check(w.repo, updated.head, "test", "success")
                call = fakes.calls_for("checking")[-1]
                reply = ci(dict(call))
                assert reply is not None and reply["outcome"] == "green"
                await send_outcome(
                    k.engine, identifier, state="checking", outcome="green", detail=reply["detail"]
                )
                return await k.result(identifier)

        assert asyncio.run(scenario())["state"] == "merged"
        states = fakes.states()
        assert states[3:] == ["checking", "waiting", "checking", "reviewing", "merging", "merged"]
        # No fix round was dispatched, and no decision was asked.
        assert not fakes.calls_for("fixing-checks") and not fakes.calls_for("fixing")
        assert not fakes.questions
        (wait,) = fakes.calls_for("waiting")
        detail = wait["detail"]
        assert detail["need"] == BASE_GREEN and detail["base_head"] == base
        assert detail["base_failed"] == ["test"] and detail["head"] == head
        moved = [e for e in fakes.events if e["state"] == "waiting"]
        assert moved[0]["outcome"] == RED_ON_BASE
        # No check was re-run (rerun = 0).
        assert not w.fake.seen("checks/rerequest-run")


def test_a_head_failing_another_test_than_the_base_is_red_and_goes_to_a_fix() -> None:
    with world() as w:
        _, head = red_on_base(w, base_log=OTHER)
        ci = CiAdapter(w.port, w.target_of)
        stay = {"outcomes": sorted(TABLE.states["checking"].next)}
        call = {"tenant": TENANT, "item": "ITEM-1", "state": "checking", "dispatch": 3}
        red = ci({**call, "cause": "outcome", "detail": stay})
        assert red is not None and red["outcome"] == "red" and red["detail"]["head"] == head
        # A table without the outcome is answered red as before, the same test or not.
        assert RED_ON_BASE not in TABLE.states["fixing"].next


def test_the_same_test_red_on_base_is_red_on_base_only_on_a_stay_that_takes_it() -> None:
    with world() as w:
        red_on_base(w)
        ci = CiAdapter(w.port, w.target_of)
        call = {"tenant": TENANT, "item": "ITEM-1", "state": "checking-after-fix", "dispatch": 3}
        stay = {"outcomes": sorted(TABLE.states["checking-after-fix"].next)}
        on_base = ci({**call, "cause": "outcome", "detail": stay})
        assert on_base is not None and on_base["outcome"] == RED_ON_BASE
        assert TABLE.states["checking-after-fix"].next[RED_ON_BASE] == "waiting-after-fix"
        assert TEST in json.dumps(on_base["detail"]["base_output"])
        older = ci({**call, "cause": "outcome", "detail": {"outcomes": ["green", "red"]}})
        assert older is not None and older["outcome"] == "red"


def test_an_unrelated_failure_answer_is_one_decision_carrying_both_outputs() -> None:
    secret = "ghp_" + "x" * 36
    log = f"{TEST}\nGITHUB_TOKEN={secret}"
    output = {"checks": [{"check": "test", "log": log, "failure": {"failed_tests": []}}]}
    red = {"outcome": "red", "detail": {"head": H, "finding": "checks failed: test",
                                        "failed": ["test"], "output": output}}  # fmt: skip
    why = "test_counts_to_ten fails the same way on main; this change does not touch it"
    unrelated = {
        "outcome": UNRELATED,
        "detail": {"head": H, "answers": {"codes": "u", "reasons": {"0": why}}},
    }
    fakes = Fakes(script={"checking": [red], "fixing-checks": [unrelated]})
    assert stopped_or_merged(fakes, TABLE) == "escalated"
    # One fix round only, and one decision; the table does not answer it itself.
    assert len(fakes.calls_for("fixing-checks")) == 1
    (question,) = fakes.questions
    assert question["state"] == "fixing-checks" and question["outcome"] == UNRELATED
    detail = question["detail"]
    assert detail["check_output"] == output
    assert detail["fixer_output"]["answers"]["reasons"] == {"0": why}
    assert detail["failed"] == ["test"]
    assert fakes.states()[-2:] == ["decision", "escalated"]
    # The timeline serves the decision without either output (sy-red-on-base, security): what
    # a check printed, and what a fixer wrote having read it, stay on the item's record.
    assert any(secret in json.dumps(e, default=str) for e in fakes.events)
    served = [_served(event_for(e)) for e in fakes.events if e.get("decision")]
    assert served and all(secret not in json.dumps(e) for e in served)
    assert all(why not in json.dumps(e) and TEST not in json.dumps(e) for e in served)
    shown = served[-1]["facts"]["decision"]["question"]
    assert shown["outcome"] == UNRELATED and shown["detail"]["answers"] == {"codes": "u"}


def test_the_fixer_is_asked_for_and_the_worker_reads_an_unrelated_failure_answer() -> None:
    stay = {
        "head": H,
        "finding": "checks failed: test",
        "failed": ["test"],
        "outcomes": sorted(TABLE.states["fixing-checks"].next),
    }
    config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
    made = brief(FIX, Work(LANE, REPO, {"outcome": "o"}), {**CALL, "detail": dict(stay)}, config)
    assert made["unrelated"] == ["test"] and UNRELATED_RULE in made["text"]
    said = {"answers": {"test": {"answer": UNRELATED, "reason": "red on main too"}}}
    result = entry._unrelated_result(made, "done\n" + json.dumps(said), H)
    assert result == {
        "outcome": UNRELATED,
        "head": H,
        "answers": {"codes": "u", "reasons": {"0": "red on main too"}},
    }
    # No reason, or a brief that hands no check: no such answer.
    bare = {"answers": {"test": {"answer": UNRELATED}}}
    assert entry._unrelated_result(made, json.dumps(bare), H) is None
    assert entry._unrelated_result({}, json.dumps(said), H) is None
    got = outcome_of("fixing-checks", json.dumps(result), 0.0, stay)
    assert got is not None and got["outcome"] == UNRELATED
    assert got["detail"]["answers"]["codes"] == "u"
    # An older table's fix is not asked.
    older = {**stay, "outcomes": ["fixed", "no-change", "stuck"]}
    made = brief(FIX, Work(LANE, REPO, {"outcome": "o"}), {**CALL, "detail": older}, config)
    assert "unrelated" not in made


def test_an_unrelated_failure_answer_beside_a_commit_is_not_dropped(tmp_path: pathlib.Path) -> None:
    """A fixer that commits a fix for one failed check and answers another unrelated-failure:
    the commit is pushed, and the result is unrelated-failure on the pushed head, so a person
    decides with both outputs rather than the answer being lost as fixed."""
    from tests.test_worker_entry import brief as job
    from tests.test_worker_entry import push_branch

    bare = make_remote(tmp_path)
    before = push_branch(tmp_path, bare, "feature.txt")
    said = {"answers": {"lint": {"answer": UNRELATED, "reason": "red on main too"}}}
    agent = agent_command(tmp_path, "commit-say:fix.txt:" + json.dumps(said))
    status, text = run_worker(tmp_path / "job", job(bare, "fix", agent, unrelated=["test", "lint"]))
    assert status == 0, text
    result = json.loads(text)
    pushed = remote_head(bare, "sortyard/ITEM-7")
    assert pushed is not None and pushed != before
    assert result == {
        "outcome": UNRELATED,
        "head": pushed,
        "answers": {"codes": "-,u", "reasons": {"1": "red on main too"}},
    }
