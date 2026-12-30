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
from datetime import timedelta
from typing import Any

import pytest

from sortyard.api.handlers import _served
from sortyard.kernel.item import RED_ON_BASE, UNRELATED, send_outcome
from sortyard.kernel.ledger import event_for
from sortyard.kernel.preflight import NEED_OWNER
from sortyard.kernel.states import load, shipped_text
from sortyard.lane.github import (
    BASE_GREEN,
    CONFLICTED,
    CiAdapter,
    GitHubError,
    base_green,
)
from sortyard.lane.worker import FIX, UNRELATED_RULE, Work, WorkerConfig, brief, outcome_of
from sortyard.services import worker as entry
from tests.test_item_workflow import Fakes, kernel, stopped_or_merged, until
from tests.test_lane_github import LANE, REPO, TENANT, World
from tests.test_red_carries_failure import LOG, TEST, Looks, OnGitHub, world
from tests.worker_harness import agent_command, make_remote, remote_head, run_worker

TABLE = load(shipped_text())
WAIT = "waiting-on-base"
H = "a" * 40
CALL = {"tenant": TENANT, "item": "ITEM-1", "state": "fixing-checks", "dispatch": 5, "attempt": 0}
OTHER = (
    b"===================== short test summary info =====================\n"
    b"FAILED tests/test_other.py::test_own - AssertionError: no\n"
    b"=============== 1 failed, 12 passed in 1.00s ===============\n"
)


@dataclass
class Waits(OnGitHub):
    """The CI states on the CI adapter, and the base-green wait on the lane runtime's own need
    owner (`runtime.build`'s, the one the kernel service dispatches and its observer polls)."""

    need: Any = None

    def owner(self, call: Mapping[str, Any]) -> Any:
        detail = call.get("detail") or {}
        if call["state"].startswith("waiting") and detail.get("need") == BASE_GREEN:
            self.calls.append(call)
            return self.need.owners[NEED_OWNER](dict(call))
        return super().owner(call)


def lane_runtime(w: World, monkeypatch: pytest.MonkeyPatch, fakes: Waits | None = None) -> Any:
    """The lane runtime as the kernel service builds it, on the strict GitHub fake. Its
    observer reads the open stays from `fakes` as the projection would: the item's current
    stay, shaped as its owner's last call (tenant, item, state, owner, dispatch, detail)."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from sortyard.kernel.capabilities import Repository
    from sortyard.lane import runtime

    def open_stays() -> list[dict[str, Any]]:
        if fakes is None or not fakes.events:
            return []
        state = TABLE.states[fakes.events[-1]["state"]]
        calls = fakes.calls_for(state.name)
        if state.owner is None or not calls:
            return []
        return [{**calls[-1], "owner": state.owner}]

    declared = Repository(REPO)
    lane: Any = SimpleNamespace(repositories={REPO: declared})
    spec = SimpleNamespace(
        lane="l",
        repository=REPO,
        base="main",
        needs=(),
        spec={},
        item="ITEM-1",
        title="t",
        admission=None,
        pushed=None,
        attempt=None,
    )
    items = SimpleNamespace(
        spec=lambda t, i: spec,
        record_probe=None,
        reviewed_head=None,
        reviewed_commit=None,
        stay_open=None,
        serial=None,
        holding_open=None,
        open_stays=open_stays,
    )
    monkeypatch.setattr(runtime, "Items", lambda connect: items)
    return runtime.build(
        connect=MagicMock(),
        lanes={"l": lane},
        github=w.port,
        jobs=MagicMock(),
        config=MagicMock(),
        probes={"runner-pool": MagicMock()},
        choose=MagicMock(),
        ci_outage=lambda: False,
    )


def red_on_base(w: World, base_log: bytes = LOG) -> tuple[str, str]:
    w.fake.granted["walwarden"]["actions"] = "read"
    base = w.repo.refs["refs/heads/main"]
    said = {"title": "T", "summary": "S"}
    w.fake.check(w.repo, base, "test", "failure", output=said, log=base_log)
    head = w.open().head
    w.fake.check(w.repo, head, "test", "failure", output=said, log=LOG)
    return base, head


def test_red_on_base_waits_with_no_fix_round_and_resumes_when_the_base_is_green(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with world() as w:
        base, head = red_on_base(w)
        ci = CiAdapter(w.port, w.target_of, lambda: False, count=Looks().count)
        fakes = Waits(ci=ci)
        built = fakes.need = lane_runtime(w, monkeypatch, fakes)

        async def scenario() -> Any:
            async with kernel(fakes, TABLE) as k:
                identifier = await k.start(table=TABLE)
                await k.idle_in(identifier, WAIT)
                observer = built.observer(k.engine)  # the kernel service's own poller
                # The base stays red for two days: no limit ends the wait, no decision is asked,
                # and the observer's passes send nothing.
                assert await observer.run_pass() == 0
                for dispatched in (2, 3, 4):
                    await k.clock.advance(timedelta(hours=24, minutes=1))
                    await until(
                        lambda: asyncio.sleep(0, len(fakes.calls_for(WAIT))),
                        lambda n, d=dispatched: n == d,  # type: ignore[misc]
                        "the base-green wait dispatched again",
                    )
                    await k.idle_in(identifier, WAIT)
                    assert fakes.calls_for(WAIT)[-1]["detail"]["need"] == BASE_GREEN
                    assert await observer.run_pass() == 0
                assert len(fakes.calls_for(WAIT)) == 4  # dispatched again at each limit
                assert not fakes.questions and "escalated" not in fakes.states()
                # The base goes green: a new commit on main whose check passed. The observer's
                # next pass sees it through the runtime's look and delivers the outcome.
                green = w.fake.push(w.repo, "main")
                w.fake.check(w.repo, green, "test", "success")
                assert await observer.run_pass() == 1
                # Checked again: the red head is brought up to date from the green base.
                await k.idle_in(identifier, "checking")
                waited = fakes.calls_for("checking")[-1]["detail"].get(BASE_GREEN)
                assert waited == {"head": head, "base_head": base}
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
        states = [
            state for i, state in enumerate(fakes.states()) if fakes.states()[i - 1 : i] != [state]
        ]
        assert states[3:] == ["checking", WAIT, "checking", "reviewing", "merging", "merged"]
        # No fix round was dispatched, and no decision was asked.
        assert not fakes.calls_for("fixing-checks") and not fakes.calls_for("fixing")
        assert not fakes.questions
        detail = fakes.calls_for(WAIT)[0]["detail"]
        assert detail["need"] == BASE_GREEN and detail["base_head"] == base
        assert detail["base_failed"] == ["test"] and detail["head"] == head
        moved = [e for e in fakes.events if e["state"] == WAIT]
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
        assert TABLE.states["checking-after-fix"].next[RED_ON_BASE] == WAIT + "-after-fix"
        assert TEST in json.dumps(on_base["detail"]["base_log"]["output"])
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
    assert detail["check_log"] == {"output": output}
    assert detail["fixer_log"]["output"]["answers"]["reasons"] == {"0": why}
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


def test_a_conflict_fix_merges_the_base_and_is_not_asked_for_the_old_failure() -> None:
    """A red head in conflict with its base (sy-red-conflict-merges-base): the fix merges the
    base. It is not told to reproduce the old head's failed checks, and it is not offered the
    unrelated-failure answer, which would send a pushed merge to a decision. The red checks
    are evidence only (`red_checks`); a `failed` beside the conflict changes nothing."""
    config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
    outcomes = sorted(TABLE.states["fixing-checks"].next)
    conflicted = {"head": H, "finding": CONFLICTED + H, "outcomes": outcomes}
    for stay in ({**conflicted, "red_checks": ["test"]}, {**conflicted, "failed": ["test"]}):
        made = brief(FIX, Work(LANE, REPO, {"outcome": "o"}), {**CALL, "detail": stay}, config)
        assert "merge origin/main" in made["text"], made["text"][:400]
        assert "reproduce the failed checks here" not in made["text"]
        assert "unrelated" not in made and UNRELATED_RULE not in made["text"]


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
        "pushed": pushed,
        "branch": "sortyard/ITEM-7",
        "answers": {"codes": "-,u", "reasons": {"1": "red on main too"}},
    }


def test_a_behind_head_red_on_a_red_base_is_not_brought_up_to_date_before_the_base_is_green() -> (
    None
):
    """The comparison with the base comes before the branch update (C3): with both heads red on
    the same test, no update starts a new check while the base is still red."""
    with world() as w:
        red_on_base(w)
        ci = CiAdapter(w.port, w.target_of)
        newer = w.fake.push(w.repo, "main")  # the base moves on, still red on the same test
        w.fake.check(w.repo, newer, "test", "failure", output={"title": "T"}, log=LOG)
        call = {"tenant": TENANT, "item": "ITEM-1", "state": "checking", "dispatch": 3}
        stay = {"outcomes": sorted(TABLE.states["checking"].next)}
        on_base = ci({**call, "cause": "outcome", "detail": stay})
        assert on_base is not None and on_base["outcome"] == RED_ON_BASE
        assert on_base["detail"]["base_head"] == newer
        assert w.repo.pull_of("sortyard/ITEM-1").updates == 0


def test_a_base_green_again_on_the_same_commit_sends_no_fix_on_the_old_failure() -> None:
    """Back from the base-green wait with the base at the same commit (a run there went green)
    and the head unchanged: its failure predates the base going green, so it is not sent to a
    fixer; the stay waits for a fresh check (no re-run, SY-DEC-040)."""
    with world() as w:
        base, head = red_on_base(w)
        ci = CiAdapter(w.port, w.target_of)
        call = {"tenant": TENANT, "item": "ITEM-1", "state": "checking", "dispatch": 3}
        stay = {"outcomes": sorted(TABLE.states["checking"].next)}
        on_base = ci({**call, "cause": "outcome", "detail": stay})
        assert on_base is not None and on_base["outcome"] == RED_ON_BASE
        w.fake.check(w.repo, base, "test", "success")  # the base's check goes green, same commit
        detail = on_base["detail"]
        assert base_green(w.port, w.target_of(TENANT, "ITEM-1"), detail) is True
        back = {**stay, BASE_GREEN: {"head": head, "base_head": base}}
        assert ci({**call, "dispatch": 5, "cause": "outcome", "detail": back}) is None
        assert w.repo.pull_of("sortyard/ITEM-1").head == head
        assert not w.fake.seen("checks/rerequest-run")
        # A fresh check of the head, red again on its own: a fix is sent as usual.
        fresh = {**stay, BASE_GREEN: {"head": "f" * 40}}
        red = ci({**call, "dispatch": 6, "cause": "outcome", "detail": fresh})
        assert red is not None and red["outcome"] == "red"


def test_a_head_failure_naming_no_test_is_not_matched_to_the_base_by_the_check_name() -> None:
    """The same check's name is no evidence of the same failure: a head whose log names no
    failed test (a compiler error) is red, not red-on-base, though the base fails that check."""
    compiler = b"error[E0308]: mismatched types\nerror: could not compile\n"
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "read"
        base = w.repo.refs["refs/heads/main"]
        said = {"title": "T", "summary": "S"}
        w.fake.check(w.repo, base, "test", "failure", output=said, log=LOG)
        head = w.open().head
        w.fake.check(w.repo, head, "test", "failure", output=said, log=compiler)
        ci = CiAdapter(w.port, w.target_of)
        stay = {"outcomes": sorted(TABLE.states["checking"].next)}
        call = {"tenant": TENANT, "item": "ITEM-1", "state": "checking", "dispatch": 3}
        red = ci({**call, "cause": "outcome", "detail": stay})
        assert red is not None and red["outcome"] == "red"


# sy-unrelated-failure-base-merge-progress: a fix round on the same work stops at a person even
# when a base update gave it a new head. A table whose fixing-checks sends an unrelated-failure
# answer back to the checks (the T6 table change), with that answer in its unchanged-by or not.
FIX_CHECKS = (
    'next = { fixed = "checking", no-change = "decision", checks-green = "reviewing", '
    'stuck = "decision", unrelated-failure = "decision",'
)


def recheck_table(unchanged_by: list[str], *, no_change: str = "decision") -> Any:
    text = shipped_text()
    assert FIX_CHECKS in text
    words = ", ".join(f'"{w}"' for w in unchanged_by)
    again = FIX_CHECKS.replace('unrelated-failure = "decision"', 'unrelated-failure = "checking"')
    again = again.replace('no-change = "decision"', f'no-change = "{no_change}"')
    text = text.replace(FIX_CHECKS, f"progress = {{ unchanged-by = [{words}] }}\n{again}")
    return load(text)


T6 = recheck_table(["no-change", UNRELATED])
WHY = {"answers": {"codes": "u", "reasons": {"0": "test fails the same way on main"}}}


@dataclass
class BaseMoves(OnGitHub):
    """The CI adapter on the fake GitHub; each fix Job answers `answer` (unrelated-failure or
    no-change), and the base moves on while it runs, so the next look at a red head brings its
    branch up to date. After `commit`, the fixer pushed a commit of its own beside its answer
    (the worker's `pushed` names it); after `moved`, a base update landed on the branch before
    the fixer cloned it, so it answers on that head with nothing pushed. Either is red."""

    w: Any = None
    commit: bool = False
    moved: bool = False
    answer: str = UNRELATED

    def owner(self, call: Mapping[str, Any]) -> Any:
        if call["state"] != "fixing-checks":
            return super().owner(call)
        self.calls.append(call)
        head, pushed = call["detail"]["head"], {}
        first = len(self.calls_for("fixing-checks")) == 1
        if first and (self.commit or self.moved):
            main = self.w.repo.refs["refs/heads/main"]
            parents = [head, main] if self.moved else None
            head = self.w.fake.push(self.w.repo, "sortyard/ITEM-1", parents=parents)
            self.w.fake.check(self.w.repo, head, "test", "failure", output={"title": "T"}, log=LOG)
            pushed = {"pushed": head} if self.commit else {}
        if not first:
            return {"outcome": "stuck", "detail": {"head": head, "reason": "a second fix"}}
        self.w.fake.push(self.w.repo, "main")  # the base moves on (green: no check on it)
        why = WHY if self.answer == UNRELATED else {}
        return {"outcome": self.answer, "detail": {"head": head, **pushed, **why}}


def base_update_round(
    table: Any, h2: str, *, commit: bool = False, moved: bool = False, answer: str = UNRELATED
) -> tuple[BaseMoves, str, Any]:
    """Red on H, the fixer answers unrelated-failure, the CI adapter updates the branch to H2
    (a merge of the base only) and H2's check comes in `h2` ("failure" or "success"): the
    item's end, and the red or green reply the adapter gave for H2."""
    with world() as w:
        head = w.open().head
        w.fake.check(w.repo, head, "test", "failure", output={"title": "T"}, log=LOG)
        ci = CiAdapter(w.port, w.target_of, lambda: False, count=Looks().count)
        fakes = BaseMoves(ci=ci, w=w, commit=commit, moved=moved, answer=answer)

        async def scenario() -> tuple[str, Any]:
            async with kernel(fakes, table) as k:
                identifier = await k.start(table=table)
                await k.idle_in(identifier, "checking")
                await until(
                    lambda: asyncio.sleep(0, w.repo.pull_of("sortyard/ITEM-1").updates),
                    lambda n: n == 1,
                    "the branch brought up to date from the base",
                )
                updated = w.repo.pull_of("sortyard/ITEM-1").head
                assert w.repo.commits[updated][1] == w.repo.refs["refs/heads/main"]
                w.fake.check(w.repo, updated, "test", h2, output={"title": "T"}, log=LOG)
                reply = ci(dict(fakes.calls_for("checking")[-1]))
                assert reply is not None and reply["detail"]["head"] == updated
                await send_outcome(
                    k.engine,
                    identifier,
                    state="checking",
                    outcome=reply["outcome"],
                    detail=reply["detail"],
                )
                await until(
                    lambda: asyncio.sleep(0, fakes.states()),
                    lambda s: s[-1:] in (["escalated"], ["merged"]),
                    "escalated or merged",
                )
                return fakes.states()[-1], reply

        end, reply = asyncio.run(scenario())
        return fakes, end, reply


def test_red_again_on_a_base_merge_of_an_unrelated_failure_head_is_no_progress() -> None:
    """CASE 1: no second fix Job; a no-progress decision, which a person answers."""
    fakes, end, reply = base_update_round(T6, "failure")
    assert end == "escalated"
    assert len(fakes.calls_for("fixing-checks")) == 1
    (fix,) = fakes.calls_for("fixing-checks")
    # The red reply names the head the update was made from.
    assert reply["outcome"] == "red"
    assert reply["detail"]["base_merged_from"] == [fix["detail"]["head"]]
    stop = [e for e in fakes.events if e["state"] == "decision"][-1]
    assert stop["cause"] == "no-progress"
    assert fakes.states()[-2:] == ["decision", "escalated"]


def test_green_on_the_base_merge_goes_on_with_no_decision() -> None:
    """CASE 2."""
    fakes, end, reply = base_update_round(T6, "success")
    assert reply["outcome"] == "green" and end == "merged"
    assert len(fakes.calls_for("fixing-checks")) == 1
    assert not fakes.questions and "decision" not in fakes.states()


def test_a_commit_the_fixer_pushed_beside_its_answer_is_new_work_and_fixed_again() -> None:
    """CASE 3: the fixer's own commit is new work; red on the base merge of it goes to a fix."""
    fakes, end, reply = base_update_round(T6, "failure", commit=True)
    assert reply["outcome"] == "red" and reply["detail"]["base_merged_from"]
    assert len(fakes.calls_for("fixing-checks")) == 2
    assert all(e.get("cause") != "no-progress" for e in fakes.events)
    assert end == "escalated"  # the second fix's stuck, a person's


def test_a_table_without_unrelated_failure_in_unchanged_by_behaves_as_before() -> None:
    """CASE 4: the base-merged head is fixed again, as before this change."""
    fakes, _, reply = base_update_round(recheck_table(["no-change"]), "failure")
    assert reply["outcome"] == "red"
    assert len(fakes.calls_for("fixing-checks")) == 2
    assert all(e.get("cause") != "no-progress" for e in fakes.events)


def test_red_on_a_base_merge_after_a_no_change_answer_is_no_progress() -> None:
    """The fixer answers no-change and the item goes back to the checks; the CI adapter brings
    the branch up to date (a base merge only) and it is red again: a person's no-progress
    decision, no second fix Job."""
    table = recheck_table(["no-change", UNRELATED], no_change="checking")
    fakes, end, reply = base_update_round(table, "failure", answer="no-change")
    (fix,) = fakes.calls_for("fixing-checks")
    assert reply["outcome"] == "red"
    assert reply["detail"]["base_merged_from"] == [fix["detail"]["head"]]
    stop = [e for e in fakes.events if e["state"] == "decision"][-1]
    assert stop["cause"] == "no-progress" and end == "escalated"


def test_a_head_a_base_update_moved_before_the_fixer_cloned_it_is_not_its_push() -> None:
    """The branch was brought up to date between the fix's dispatch and its clone: the fixer
    answers unrelated-failure on that head with nothing pushed (no `pushed`). That head is one
    it left unchanged, not new work: red on a further base merge of it is no progress."""
    fakes, end, reply = base_update_round(T6, "failure", moved=True)
    assert len(fakes.calls_for("fixing-checks")) == 1
    assert reply["outcome"] == "red" and len(reply["detail"]["base_merged_from"]) >= 2
    stop = [e for e in fakes.events if e["state"] == "decision"][-1]
    assert stop["cause"] == "no-progress" and end == "escalated"


def test_only_the_worker_s_push_evidence_marks_an_unrelated_failure_as_new_work() -> None:
    """The worker's result names the head it pushed beside its answer (`pushed`); the outcome
    carries it only then. An answer with nothing pushed carries none, whatever its head, so a
    recorded result without it replays as before."""
    fix = {**CALL, "detail": {"head": H}}
    answer = {"outcome": UNRELATED, "head": H, **WHY}
    pushed = outcome_of("fixing-checks", json.dumps({**answer, "pushed": H}), 0.0, fix)
    plain = outcome_of("fixing-checks", json.dumps(answer), 0.0, fix)
    other = outcome_of("fixing-checks", json.dumps({**answer, "pushed": "b" * 40}), 0.0, fix)
    assert pushed is not None and pushed["detail"]["pushed"] == H
    assert plain is not None and "pushed" not in plain["detail"]
    assert other is not None and "pushed" not in other["detail"]


class Flaky:
    """A GitHub port that shows the first base merge and fails to read the commit below it."""

    def __init__(self, port: Any, sha: str) -> None:
        self._port, self._sha = port, sha

    def __getattr__(self, name: str) -> Any:
        return getattr(self._port, name)

    def parents(self, token: Any, repository: str, sha: str) -> Any:
        if sha == self._sha:
            raise GitHubError(502, "GET", f"/repos/{repository}/commits/{sha}", "a read failed")
        return self._port.parents(token, repository, sha)


def test_a_failed_deeper_read_keeps_the_base_merge_github_showed() -> None:
    """H2 is a base merge of H on GitHub's evidence; reading H's own parents fails: the red
    still names H."""
    with world() as w:
        h = w.open().head
        h2 = w.fake.push(w.repo, "sortyard/ITEM-1", parents=[h, w.repo.refs["refs/heads/main"]])
        ci = CiAdapter(w.port, w.target_of, lambda: False, count=Looks().count)
        ci._port = Flaky(w.port, h)
        w.fake.check(w.repo, h2, "test", "failure", output={"title": "T"}, log=LOG)
        w.fake.push(w.repo, "main")
        w.repo.pull_of("sortyard/ITEM-1").conflict = True
        call = {"tenant": TENANT, "item": "ITEM-1", "state": "checking", "dispatch": 3}
        red = ci({**call, "cause": "outcome", "detail": {}})
        assert red is not None and red["outcome"] == "red"
        assert red["detail"]["base_merged_from"] == [h]


def test_a_conflicted_red_names_the_base_merges_its_head_is() -> None:
    """A red whose update GitHub refuses for a conflict still names the heads its head is with
    only base merges on top: a second fix is not sent for the same work."""
    with world() as w:
        h = w.open().head
        h2 = w.fake.push(w.repo, "sortyard/ITEM-1", parents=[h, w.repo.refs["refs/heads/main"]])
        w.fake.check(w.repo, h2, "test", "failure", output={"title": "T"}, log=LOG)
        w.fake.push(w.repo, "main")
        pull = w.repo.pull_of("sortyard/ITEM-1")
        pull.conflict = True
        ci = CiAdapter(w.port, w.target_of, lambda: False, count=Looks().count)
        call = {"tenant": TENANT, "item": "ITEM-1", "state": "checking", "dispatch": 3}
        red = ci({**call, "cause": "outcome", "detail": {}})
        assert red is not None and red["outcome"] == "red"
        assert red["detail"]["finding"].startswith(CONFLICTED)
        assert red["detail"]["base_merged_from"] == [h]
