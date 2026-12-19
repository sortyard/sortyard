"""Rollback across the merge gate (sy-refusal-after-findings-waive, R9; estate-gitops#449 review).

The gate's routes send a fix's head from its checks straight to a review, and a head with
findings to a person: a history the release before the gate (5496dcb8, `tests/
item_pre_merge_gate.py`) cannot replay, since at that point it enters a merge stay. The follower
rolls back to the last good release on a failed install, so the routes stay off until the
installation turns them on (chart `mergeGate.routes`; `item.MERGE_GATE_ENV`), in a later install
than the first one with the gate. These tests hold the code to that:

- an item started with the routes off records the history the code before records, merge
  stays and the merge adapter's `unreviewed` included, so a rollback replays it;
- each of its level 9 merge stays still names the head a review approved, or None, which the
  merge adapter never merges (tests/test_refusal_after_findings_waive.py);
- an item started with the routes on does not replay under the code before (why they are off).
"""

from __future__ import annotations

import asyncio
import pathlib
from dataclasses import dataclass, field
from typing import Any

import pytest

from sortyard.engine import Engine, Recorded
from sortyard.engine.testing import local_engine
from sortyard.kernel import item as current_item
from sortyard.kernel.item import APPROVED, MERGE_GATE_ENV, send_outcome, send_request, start_item
from sortyard.kernel.states import shipped
from sortyard.kernel.store import Items
from sortyard.lane import runtime
from sortyard.lane.github import MergeAdapter
from sortyard.lane.worker import job_name
from sortyard.services import kernel as kernel_service
from tests import item_pre_merge_gate
from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive
from tests.runtime_harness import world as world_of
from tests.test_fix_diff_review import _GAP, HELD, _granted
from tests.test_item_workflow import (
    OPERATOR,
    REVIEW_FIRST_PATH,
    SILENT,
    Fakes,
    Kernel,
    case_3_rebuilt_after_an_approval,
    first,
    merged_once,
    rebuilt_head_through_the_lane_runtime,
    replayed_to_the_end,
    review_first_text,
    run_review_first,
    serving,
    watch_reviews,
)
from tests.test_lane_github import call, world

H, E = "a" * 40, "e" * 40


def _fix_round(item: str, routed: bool = False) -> Fakes:
    """Findings on H, a fix to E, green checks on E; E (no review saw it) goes to a review,
    which approves it, and the item then waits in a merge stay. Unrouted, the merge adapter
    sends E there from a first merge stay."""
    sent = {"outcome": "unreviewed", "detail": {"head": E, "since": H}}
    findings = {"head": H, "finding": "naming", "findings": [first("naming")]}
    return Fakes(
        script={
            f"{item}/checking": [{"outcome": "green", "detail": {"head": H}}],
            f"{item}/reviewing": [
                {"outcome": "findings", "detail": findings},
                {"outcome": "approved", "detail": {"head": E}},
            ],
            f"{item}/fixing": [{"outcome": "fixed", "detail": {"head": E}}],
            f"{item}/checking-after-fix": [{"outcome": "green", "detail": {"head": E}}],
            f"{item}/merging": [SILENT] if routed else [sent, SILENT],
        }
    )


def _run(fakes: Fakes, item: str, *, routes: bool, stays: int) -> Recorded:
    """Run `item` under the current code until it waits in its `stays`-th merge stay, then hand
    it to the code before the gate (a rollback: a new worker replays the whole history) and
    report the merge: what the engine recorded at the end."""

    async def scenario() -> Recorded:
        async with local_engine() as local:
            engine = local.engine
            kernel = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            async with serving(engine, fakes, current_item):
                identifier = await start_item(
                    engine, item, tenant="acme", table=shipped(), merge_gate=routes
                )
                while len(fakes.calls_for("merging")) < stays:
                    await asyncio.sleep(0.05)
                await kernel.idle_in(identifier, "merging")
            async with serving(engine, fakes, item_pre_merge_gate):
                await send_outcome(engine, identifier, state="merging", outcome="merged")
                return await replayed_to_the_end(engine, identifier)

    return asyncio.run(asyncio.wait_for(scenario(), 120))


def _states(fakes: Fakes, item: str) -> list[str]:
    return [e["state"] for e in fakes.events if e["item"] == item]


def test_routes_are_off_unless_the_installation_turns_them_on(monkeypatch: Any) -> None:
    monkeypatch.delenv(MERGE_GATE_ENV, raising=False)
    assert not current_item.merge_gate_routes()
    monkeypatch.setenv(MERGE_GATE_ENV, "true")
    assert current_item.merge_gate_routes()


def test_a_fix_round_with_the_routes_off_replays_under_the_code_before_the_gate(
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv(MERGE_GATE_ENV, "false")
    fakes = _fix_round("OFF")
    ended = _run(fakes, "OFF", routes=False, stays=2)
    assert (ended.status, ended.defect) == ("completed", None), ended
    states = _states(fakes, "OFF")
    at = states.index("checking-after-fix")
    # The way the code before goes: the merge stay first, sent to a review by the adapter.
    assert states[at:] == ["checking-after-fix", "merging", "reviewing", "merging", "merged"]
    first_stay, second_stay = fakes.calls_for("merging")
    # Under the current code the stays still name what a review approved: E, unseen, nothing;
    # then E, once its review approved it. The adapter merges only the latter.
    assert first_stay["detail"][APPROVED] is None
    assert second_stay["detail"][APPROVED] == E


def test_a_fix_round_started_without_the_routes_by_default_replays_too(monkeypatch: Any) -> None:
    """start_item reads the installation's setting when not told (the API's way)."""
    monkeypatch.delenv(MERGE_GATE_ENV, raising=False)
    fakes = _fix_round("DEFAULT")

    async def scenario() -> Recorded:
        async with local_engine() as local:
            engine = local.engine
            kernel = Kernel(engine, None, fakes)  # type: ignore[arg-type]
            async with serving(engine, fakes, current_item):
                identifier = await start_item(engine, "DEFAULT", tenant="acme", table=shipped())
                while len(fakes.calls_for("merging")) < 2:
                    await asyncio.sleep(0.05)
                await kernel.idle_in(identifier, "merging")
            async with serving(engine, fakes, item_pre_merge_gate):
                await send_outcome(engine, identifier, state="merging", outcome="merged")
                return await replayed_to_the_end(engine, identifier)

    ended = asyncio.run(asyncio.wait_for(scenario(), 120))
    assert (ended.status, ended.defect) == ("completed", None), ended


def test_a_fix_round_with_the_routes_on_does_not_replay_under_the_code_before_it() -> None:
    """Why the routes wait for a rollback target that has them: the fix's head goes from its
    checks straight to a review, where the code before enters a merge stay; the engine refuses
    the history (a replay mismatch, not an error of the item's own)."""
    fakes = _fix_round("ON", routed=True)
    ended = _run(fakes, "ON", routes=True, stays=1)
    states = _states(fakes, "ON")
    at = states.index("checking-after-fix")
    assert states[at : at + 3] == ["checking-after-fix", "reviewing", "merging"], states
    assert ended.status == "running" and ended.defect is not None, ended


def test_a_refusal_after_findings_and_a_waive_with_the_routes_off_replays_and_never_merges(
    monkeypatch: Any,
) -> None:
    """The estate-gitops#449 trace: findings on H, a fix leaving H, a refused review of H and an
    automatic waive, then green checks on H. With the routes off the item enters its merge stay
    as the code before does (no decision is asked there), naming no approved head, so the
    merge adapter sends it back to a review; the code before replays all of it."""
    monkeypatch.delenv(MERGE_GATE_ENV, raising=False)
    found = {"head": H, "finding": "naming", "findings": [first("naming")]}
    why = "This content was flagged for possible cybersecurity risk."
    fakes = Fakes(
        script={
            "WAIVED/checking": [{"outcome": "green", "detail": {"head": H}}] * 2,
            "WAIVED/reviewing": [
                {"outcome": "findings", "detail": found},
                {"outcome": "refused", "detail": {"head": H, "reason": why}},
            ],
            "WAIVED/fixing": [{"outcome": "no-change", "detail": {"head": H}}],
            "WAIVED/checking-after-fix": [{"outcome": "green", "detail": {"head": H}}],
            "WAIVED/merging": [SILENT],
        },
        decisions=[
            {"answer": "recheck", "reverse": "Send the item a decision request."},
            {"answer": "waive", "reverse": "Send the item a decision request."},
        ],
    )

    async def scenario() -> Recorded:
        async with local_engine() as local:
            engine = local.engine
            kernel = Kernel(engine, None, fakes)  # type: ignore[arg-type]
            async with serving(engine, fakes, current_item):
                identifier = await start_item(engine, "WAIVED", tenant="acme", table=shipped())
                while not fakes.calls_for("merging"):
                    await asyncio.sleep(0.05)
                await kernel.idle_in(identifier, "merging")
            async with serving(engine, fakes, item_pre_merge_gate):
                # What the merge adapter answers a stay naming no approved head on this table.
                await send_outcome(
                    engine,
                    identifier,
                    state="merging",
                    outcome="unreviewed",
                    detail={"head": H, "since": H},
                )
                return await replayed_to_the_end(engine, identifier)

    ended = asyncio.run(asyncio.wait_for(scenario(), 120))
    assert ended.defect is None, ended
    (stay, *_) = fakes.calls_for("merging")
    assert stay["detail"][APPROVED] is None and stay["detail"]["head"] == H
    states = _states(fakes, "WAIVED")
    at = states.index("checking-after-fix")
    assert states[at : at + 3] == ["checking-after-fix", "merging", "reviewing"], states


def test_a_head_a_review_gave_findings_on_is_reviewed_whole_never_for_an_empty_diff() -> None:
    """With the routes off, a head whose last verdict was findings reaches a merge stay naming
    no approved head (the #449 trace). The merge adapter sends it to a review of the whole
    change: a `since` of the head itself would ask for a review of nothing."""
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        found = pull.head  # the item's last verdict (findings) was on this very head
        adapter = MergeAdapter(w.port, w.target_of, reviewed_of=lambda tenant, item: found)
        takes = ["conflict", "merged", "moved", "unreviewed"]
        none: dict[str, Any] = {APPROVED: None}
        reply = adapter(call("merging", head=pull.head, outcomes=takes, **none))
        assert reply is not None and reply["outcome"] == "unreviewed", reply
        assert "since" not in reply["detail"], reply
        assert w.calls("pulls/merge") == 0


def _recheck_on_the_held_head(item: str, routes: bool) -> tuple[Fakes, Recorded]:
    """A person's granted recheck of a review held as unanswered-after-fix, and checks that
    come back green on the held head; then a rollback to the code before the routes."""
    fakes = Fakes(
        script={
            f"{item}/planning": [_GAP],
            f"{item}/checking": [{"outcome": "green", "detail": {"head": HELD}}],
            f"{item}/reviewing": [SILENT],
        },
        decisions=[_granted()],
    )

    async def scenario() -> Recorded:
        async with local_engine() as local:
            engine = local.engine
            kernel = Kernel(engine, None, fakes)  # type: ignore[arg-type]
            async with serving(engine, fakes, current_item):
                identifier = await start_item(
                    engine, item, tenant="acme", table=shipped(), merge_gate=routes
                )
                await kernel.idle_in(identifier, "waiting")
                await send_request(
                    engine, identifier, request_id="r1", answer="recheck", reason="", by=OPERATOR
                )
                while not ({"reviewing", "escalated"} & set(_states(fakes, item))):
                    await asyncio.sleep(0.05)
                await asyncio.sleep(0.2)
            async with serving(engine, fakes, item_pre_merge_gate):
                if routes:
                    return await engine.recorded(identifier)
                await send_outcome(
                    engine,
                    identifier,
                    state="reviewing",
                    outcome="approved",
                    detail={"head": HELD},
                )
                return await replayed_to_the_end(engine, identifier)

    return fakes, asyncio.run(asyncio.wait_for(scenario(), 120))


def test_a_recheck_on_the_held_head_with_the_routes_off_is_reviewed_and_replays() -> None:
    fakes, ended = _recheck_on_the_held_head("RECHECK", routes=False)
    assert ended.defect is None, ended
    states = _states(fakes, "RECHECK")
    at = len(states) - 1 - states[::-1].index("checking")
    assert states[at + 1] == "reviewing", states  # as the code before goes on: a review
    review = fakes.calls_for("reviewing")[-1]["detail"]
    assert review["head"] == HELD and "since" not in review, review  # a full one


def test_a_recheck_on_the_held_head_with_the_routes_on_goes_to_the_no_progress_decision() -> None:
    fakes, _ = _recheck_on_the_held_head("RECHECKED", routes=True)
    states = _states(fakes, "RECHECKED")
    at = len(states) - 1 - states[::-1].index("checking")
    assert states[at + 1 : at + 3] == ["decision", "escalated"], states


# sy-review-before-ci, CASE 2 and CASE 3 on a table that reviews a build before its checks
# (building.built = reviewing, reviewing.approved = checking-after-fix), with the gate's routes
# off and on: only a head a review approved and CI found green is merged.


@pytest.mark.parametrize("routes", [False, True])
def test_case_2_a_fix_head_is_reviewed_for_its_diff_and_checked_again_before_it_merges(
    routes: bool,
) -> None:
    """Findings on A, the fix pushes B, checks green on B; the gate (the kernel's route, or the
    merge adapter's `unreviewed` with the routes off) sends B to a review of its diff since A,
    which approves it; checks are read on B again, and B is merged."""
    found = {"head": H, "finding": "naming", "findings": [first("naming")]}
    unreviewed = {"outcome": "unreviewed", "detail": {"head": E, "since": H}}
    fakes = run_review_first(
        {
            "building": [{"outcome": "built", "detail": {"head": H}}],
            "reviewing": [
                {"outcome": "findings", "detail": found},
                {"outcome": "approved", "detail": {"head": E}},
            ],
            "fixing": [{"outcome": "fixed", "detail": {"head": E}}],
            "checking-after-fix": [
                {"outcome": "green", "detail": {"head": E, "checks": ["test"]}},
                {"outcome": "green", "detail": {"head": E, "checks": ["test"]}},
            ],
            "merging": [] if routes else [unreviewed],
        },
        routes=routes,
    )
    states = fakes.states()
    at = states.index("building")
    gate = [] if routes else ["merging"]
    assert states[at:] == [
        "building",
        "reviewing",
        "fixing",
        "checking-after-fix",
        *gate,
        "reviewing",
        "checking-after-fix",
        "merging",
        "merged",
    ], states
    first_review, fix_review = fakes.calls_for("reviewing")
    assert first_review["detail"]["recorded"] is None
    assert fix_review["detail"]["head"] == E and fix_review["detail"]["since"] == H
    assert fix_review["detail"]["recorded"] is None  # a review of the diff, not a verify round
    checks = [c["detail"].get("head") for c in fakes.calls_for("checking-after-fix")]
    *unapproved, merged = fakes.calls_for("merging")
    assert [stay["detail"][APPROVED] for stay in unapproved] == ([] if routes else [None])
    assert merged["detail"][APPROVED] == E
    assert len(checks) == 2  # E's checks read again after its review approved it


@pytest.mark.parametrize("routes", [False, True])
def test_case_3_a_rebuilt_head_is_reviewed_whole_with_the_routes_off_and_on(routes: bool) -> None:
    case_3_rebuilt_after_an_approval(routes=routes)


@requires_postgres
@pytest.mark.parametrize("routes", [False, True], ids=["routes-off", "routes-on"])
def test_case_3_through_the_lane_runtime_a_rebuilt_head_is_reviewed_whole(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, routes: bool
) -> None:
    """CASE 3 through the lane runtime with the gate's routes off and on: A approved, red on A,
    the fix waits on a missing dependency, the item plans again and builds B. B's reviewer, from
    the real launcher after A's verdict, is handed the whole change against the base (no
    baseline of A, no verify round, no green-CI claim); B is approved, green, and merged."""
    monkeypatch.setenv(MERGE_GATE_ENV, "true" if routes else "false")
    rebuilt_head_through_the_lane_runtime(tmp_path)


@requires_postgres
@pytest.mark.parametrize("routes", [False, True], ids=["routes-off", "routes-on"])
def test_case_2_through_the_lane_runtime_ci_runs_only_on_the_fix_head_github_merges(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, routes: bool
) -> None:
    """CASE 2, end to end through the lane runtime (GitHub and Kubernetes stand-ins): the review
    finds on A before any CI (no pull request is open); the fix pushes B, whose pull request
    starts CI on B; the gate (its route, or the merge adapter's `unreviewed` with the routes
    off) sends B to a review of its diff since A, which approves; CI is read on B and GitHub
    merges B. CI never ran on A, which no review approved."""
    monkeypatch.setenv(MERGE_GATE_ENV, "true" if routes else "false")

    async def scenario() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt"}
        async with world_of(tmp_path, adopted=review_first_text(), actions=actions) as w:
            seen = watch_reviews(w)
            heads = watch_pull_heads(w)
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states() == {"ITEM-1": "merged"}, "merged")
            finally:
                await service.kill()
            gate = [] if routes else ["merging"]
            assert w.path("ITEM-1") == [
                *REVIEW_FIRST_PATH[:4],
                "fixing",
                "checking-after-fix",
                *gate,
                "reviewing",
                "checking-after-fix",
                "merging",
                "merged",
            ]
            first_review, fix_review = seen
            assert (first_review.pulls, first_review.ci_heads) == (0, [])  # before any CI
            runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
            built_a = next(r for r in runs if r["from_state"] == "reviewing")["detail"]["head"]
            assert fix_review.brief["since"] == built_a  # its diff since A
            assert f"git diff {built_a} HEAD" in fix_review.brief["text"]
            assert "CI found it green" not in fix_review.brief["text"]
            pushed = {mode: sha for mode, sha in heads.pushes}
            fix_b = pushed["fix"]  # the fix Job's own push
            assert pushed["build"] == built_a and fix_b != built_a
            # Read when it happened, not sampled after the next Jobs ran: the pull request
            # opened on B, and no other head was ever on it.
            assert heads.opened == [fix_b], (heads.opened, built_a)
            assert heads.moved == []
            assert list(w.repo.runs) == [fix_b]  # CI ran on B only
            assert merged_once(w) == fix_b  # GitHub merged B, the head every merge ask named

    asyncio.run(scenario())


@dataclass
class PullHeads:
    """GitHub's pull requests of the world, as each event happened: the head each opened on, the
    heads later pushed onto an open one, and every push to a branch by the Job that made it."""

    opened: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    pushes: list[tuple[str, str]] = field(default_factory=list)  # (Job mode, commit)


def watch_pull_heads(w: Any) -> PullHeads:
    heads = PullHeads()
    create, push = w.fake._pulls_create, w.fake.push

    def pulls_create(repo: Any, params: Any, query: Any, body: dict[str, Any]) -> Any:
        status, pull = create(repo, params, query, body)
        heads.opened.append(str(pull["head"]["sha"]))
        return status, pull

    def pushed(repo: Any, branch: str, parents: Any = None, sha: Any = None) -> str:
        made = push(repo, branch, parents, sha)
        if any(pull.open and pull.branch == branch for pull in repo.pulls):
            heads.moved.append(made)
        # The harness pushes a Job's commits right after it ran the Job (`World.turn`).
        heads.pushes.append((str(w.ran[-1]["mode"]) if w.ran else "", made))
        return str(made)

    w.fake._pulls_create, w.fake.push = pulls_create, pushed
    return heads


@requires_postgres
@pytest.mark.parametrize("routes", [False, True], ids=["routes-off", "routes-on"])
def test_case_1_a_late_look_at_a_review_that_gave_findings_opens_no_pull_request(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, routes: bool
) -> None:
    """CASE 1 (sy-flaky-merge-gate-case-2), the cause, made deterministic: the observer's look
    at the first review's stay passed its state check while the item was still reviewing, and
    read the ended review Job only after that review's findings were recorded (a loaded pass
    loses that race). Read against its own recorded findings, the Job's verdict became an
    approval of a fix's diff, and the reviewer's look opened the pull request at approval: CI
    started on A, the head the review had just given findings on, before the fix pushed B.
    A look of a stay that closed while it read answers nothing and opens no pull request."""
    monkeypatch.setenv(MERGE_GATE_ENV, "true" if routes else "false")

    async def scenario() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt"}
        async with world_of(tmp_path, adopted=review_first_text(), actions=actions) as w:
            w.held = {"ITEM-1:fix"}  # the item waits in fixing, its fix Job not run
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states() == {"ITEM-1": "reviewing"}, "review")
                (stale,) = Items(w.connect).open_stays()  # the review's stay, as a pass read it
                # The review Job is still there when the late look reads it (the fix's launch
                # would sweep it): the cluster refuses to delete it meanwhile.
                review_job = job_name(str(stale["tenant"]), "ITEM-1", int(stale["dispatch"]))
                w.cluster.refuse_named[("DELETE", "job", review_job)] = 500
                await drive(w, service, lambda: w.states() == {"ITEM-1": "fixing"}, "fixing")
            finally:
                await service.kill()
            assert stale["state"] == "reviewing"
            assert w.repo.pulls == []  # the observer's own looks opened none either
            # The look passed its state check an instant before the findings were recorded.
            monkeypatch.setattr(
                runtime,
                "_IN_STATE",
                "SELECT 1 FROM sortyard.item WHERE (workspace_id, id) = (%s, %s) AND %s <> ''",
            )
            engine = await Engine.connect(w.target)
            observer = kernel_service.assemble(w.settings()).observer(engine)
            # The first review after a build is a whole one (sy-review-before-ci): the late look
            # reads the Job's own verdict, never an approval of a fix's diff; a look that did
            # read an approval of the closed stay would answer nothing (None).
            late = await observer.look(stale)
            assert late in (None, "findings"), late
            assert w.repo.pulls == [] and w.fake.seen("pulls/create") == []
            await w.turn()
            assert w.repo.runs == {}  # no CI on A
            assert w.states() == {"ITEM-1": "fixing"}
            w.cluster.refuse_named.clear()

    asyncio.run(scenario())
