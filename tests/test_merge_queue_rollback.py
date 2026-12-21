"""Rollback across the merge queue (sy-merge-queue-v3, CASE 5; estate-gitops #561 review).

The merge queue's workflow step (the merge adapter asked at the merging limit, and a head the
queue holds extending the stay) runs only in a workflow started with the mark
(`item.MERGE_QUEUE`, the kernel's own versioning), and only in a merging stay whose head the
merge adapter said it enqueued (`item.QUEUED_OUTCOME`): a repository that requires a queue. A
repository without one schedules, at a merging timeout, exactly what the kernel before it
(`tests/item_pre_merge_queue.py`, a frozen copy) schedules, so a history this kernel records
there replays on that one, as a rollback replays it. A queued item's does not (why the step is
behind the mark and the queue's answer).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from sortyard.engine import Registry
from sortyard.engine.testing import replay_failure, time_skipping_engine
from sortyard.kernel import item as current_item
from sortyard.kernel.item import MERGE_QUEUE, QUEUED_OUTCOME, send_outcome, start_item
from sortyard.kernel.states import shipped
from sortyard.lane.github import GitHubError
from tests import item_pre_merge_queue
from tests.pg import requires_postgres
from tests.test_item_workflow import SILENT, Fakes, Kernel, replayed_to_the_end, serving

H = "a" * 40


async def _replay(engine: Any, identifier: str, code: Any) -> str | None:
    """Replay the workflow's recorded history under `code` (a module with `register`), as a
    worker of that release would on a rollback; the replay's failure, or None."""
    states = [*shipped().states.values()]
    owners = {s.owner: (lambda call: None) for s in states if s.owner is not None}
    registry = Registry()
    code.register(registry, owners=owners, decide=lambda q: None, record=lambda e: None)
    return await replay_failure(engine, identifier, registry)


def _run(item: str, merging: list[Any]) -> tuple[Fakes, str | None]:
    """Run `item` under the current code into its merging stay and past its 30-minute limit,
    the merge adapter answering `merging` in turn; then replay its history on the kernel before
    the merge queue, as a rollback does: the replay's failure, or None."""
    fakes = Fakes(
        script={
            f"{item}/checking": [{"outcome": "green", "detail": {"head": H}}],
            f"{item}/reviewing": [{"outcome": "approved", "detail": {"head": H}}],
            f"{item}/merging": merging,
        }
    )

    async def scenario() -> str | None:
        async with time_skipping_engine() as skipping:
            engine = skipping.engine
            kernel = Kernel(engine, skipping.clock, fakes)
            async with serving(engine, fakes, current_item):
                identifier = await start_item(
                    engine, item, tenant="acme", table=shipped(), merge_gate=True
                )
                await kernel.idle_in(identifier, "merging")
                first = len(fakes.calls_for("merging"))
                await skipping.clock.advance(timedelta(minutes=31))
                while len(fakes.calls_for("merging")) <= first:
                    await asyncio.sleep(0.05)
                await kernel.idle_in(identifier, "merging")
                # The merge lands; the item ends under this kernel.
                await send_outcome(engine, identifier, state="merging", outcome="merged")
                ended = await replayed_to_the_end(engine, identifier)
                assert (ended.status, ended.defect) == ("completed", None), ended
            assert await _replay(engine, identifier, current_item) is None
            return await _replay(engine, identifier, item_pre_merge_queue)

    return fakes, asyncio.run(asyncio.wait_for(scenario(), 120))


def test_a_merging_timeout_without_a_queue_replays_on_the_kernel_before_the_merge_queue() -> None:
    """CASE 5: a repository without a merge queue (the merge adapter never says it enqueued
    the head) reaches its merging limit under this kernel; the history replays on the kernel
    before it, to the merge, with no defect."""
    fakes, failure = _run("NOQUEUE", [SILENT, SILENT, SILENT])
    assert failure is None, failure
    calls = fakes.calls_for("merging")
    # The mark is on the workflow and its merging stay; no probe ran at the limit: the limit's
    # default (the retry with a branch update) did, as the kernel before runs it.
    assert calls[0]["detail"].get(MERGE_QUEUE) is True
    assert all(c.get("cause") != "limit-status" for c in calls), calls
    assert calls[-1].get("action") == "update-branch", calls[-1]


def test_a_queued_merging_timeout_runs_the_new_step_which_the_kernel_before_cannot_replay() -> None:
    """The step does run for a repository that requires a queue (the adapter said it enqueued
    the head, and the queue holds it at the limit): a history the kernel before cannot replay,
    which is why it is behind the mark and the queue's answer."""
    queued = {"outcome": QUEUED_OUTCOME, "detail": {"head": H}}
    fakes, failure = _run("QUEUED", [queued, {"outcome": "running", "detail": {}}, SILENT])
    asked = [c for c in fakes.calls_for("merging") if c.get("cause") == "limit-status"]
    assert len(asked) == 1, fakes.calls_for("merging")
    assert failure is not None


# sy-merge-queue-retry-reenqueue: the queue state of a head is the item's and the head's. On a
# queue-enabled lane the first merge call returns while GitHub is still calculating
# mergeability; an observer's look then enqueues the head, and the merging limit passes with
# the workflow told nothing of it, so the limit's default retries the merge in a new dispatch.
# That retry reads what the earlier dispatch's look saved of the head: it never enqueues it
# again. Run as the runtime wires it (tests.test_github_contract._queue_flow: the real merge
# adapter, the store on a migrated Postgres, the production observer, the fake GitHub).


def _retried(fake: Any, k: Any, pull: Any, observe: Any, settled: Any) -> Any:
    """The first call waits on mergeability; an observer's look enqueues the head; the merging
    limit passes and the merge is retried in a new dispatch. The calls before the retry."""
    from tests.test_github_contract import asyncio_sleep

    async def run() -> int:
        await settled()
        assert pull.queued is None and _enqueues(fake) == 0  # still calculating mergeability
        assert await observe() is None  # the observer's look enqueues the head
        assert pull.queued is not None and _enqueues(fake) == 1
        first = len(k.fakes.calls_for("merging"))
        await k.clock.advance(timedelta(minutes=31))
        while len(k.fakes.calls_for("merging")) <= first:
            await asyncio_sleep()
        await settled()
        return first

    return run()


def _enqueues(fake: Any) -> int:
    return sum(1 for kind, *_ in fake.graphql if kind == "mutation")


def _dispatches(fakes: Fakes) -> set[Any]:
    return {c["dispatch"] for c in fakes.calls_for("merging") if c.get("cause") != "limit-status"}


@requires_postgres
def test_a_retry_in_a_new_dispatch_sees_the_head_an_observer_enqueued_and_waits_on_the_queue() -> (
    None
):
    """CASE 1: the retry in a new dispatch sees the head enqueued and does not enqueue it again;
    the item stays merging (asked at its next limit) until the queue merges it."""
    from tests.test_github_contract import REPO, _item_states, _queue_flow, asyncio_sleep

    async def play(k: Any, fake: Any, pull: Any, observe: Any, settled: Any) -> Any:
        await _retried(fake, k, pull, observe, settled)
        assert _enqueues(fake) == 1 and pull.queued is not None
        await k.clock.advance(timedelta(minutes=31))  # the next limit asks the queue
        await asyncio_sleep()
        await settled()
        assert _enqueues(fake) == 1
        fake.queue_merges(fake.repos[REPO], pull)
        assert (await observe())["outcome"] == "merged"
        while _item_states(k.fakes)[-1:] != ["merged"]:
            await asyncio_sleep()
        return None

    _, fakes, _ = _queue_flow(play, computing=1)
    assert len(_dispatches(fakes)) == 2, fakes.calls_for("merging")  # the retry: a new dispatch
    asked = [c for c in fakes.calls_for("merging") if c.get("cause") == "limit-status"]
    assert asked, fakes.calls_for("merging")  # the retry answered queued: its limit asks
    assert "decision" not in _item_states(fakes)


@requires_postgres
def test_a_retry_in_a_new_dispatch_never_re_enqueues_a_head_an_operator_removed() -> None:
    """CASE 2: an operator removed the pull request from the queue before the retry. The retry
    in a new dispatch does not enqueue it again, and the item reaches a person (no-progress)."""
    from tests.test_github_contract import _item_states, _queue_flow, asyncio_sleep

    async def play(k: Any, fake: Any, pull: Any, observe: Any, settled: Any) -> Any:
        await settled()
        assert await observe() is None and _enqueues(fake) == 1
        pull.queued = None  # an operator dequeues it; GitHub has recorded no removal yet
        for _ in range(4):
            if _item_states(k.fakes)[-1:] == ["escalated"]:
                break
            await k.clock.advance(timedelta(minutes=31))
            await asyncio_sleep()
        while _item_states(k.fakes)[-1:] != ["escalated"]:
            await asyncio_sleep()
        assert pull.queued is None and _enqueues(fake) == 1  # never enqueued again
        return None

    _, fakes, _ = _queue_flow(play, computing=1)
    assert len(_dispatches(fakes)) == 2, fakes.calls_for("merging")
    states = _item_states(fakes)
    assert states[states.index("merging") :] == ["merging", "merging", "decision", "escalated"]
    assert fakes.questions and fakes.questions[-1].get("cause") == "no-progress"


@requires_postgres
def test_a_retry_never_re_enqueues_a_head_whose_removal_github_recorded() -> None:
    """CASE 2, GitHub's removal event recorded (a person's dequeue) before the retry: the
    retry answers no-progress, for a person, and enqueues nothing."""
    from tests.test_github_contract import REPO, _item_states, _queue_flow, asyncio_sleep

    async def play(k: Any, fake: Any, pull: Any, observe: Any, settled: Any) -> Any:
        await settled()
        assert await observe() is None and _enqueues(fake) == 1
        fake.eject(fake.repos[REPO], pull, "MANUAL")
        await k.clock.advance(timedelta(minutes=31))
        while _item_states(k.fakes)[-1:] != ["escalated"]:
            await asyncio_sleep()
        assert pull.queued is None and _enqueues(fake) == 1
        return None

    _, fakes, _ = _queue_flow(play, computing=1)
    assert fakes.questions and fakes.questions[-1].get("cause") == "no-progress"
    assert "MANUAL" in str(fakes.questions[-1])


@requires_postgres
def test_a_head_removed_while_the_observers_enqueue_is_unsaved_is_never_enqueued_again() -> None:
    """CASE 2, across the dispatch deadline (review run 6 finding 0): GitHub takes the
    observer's enqueue, and that look's save has not landed when the merging limit passes. An
    operator removes the head before the limit's retry, in a new dispatch: the retry sends no
    second enqueue, and the item reaches a person (no-progress)."""
    import asyncio
    import threading

    from sortyard.services.red_main import ActionsGitHub
    from tests.test_github_contract import REPO, _item_states, _queue_flow, asyncio_sleep

    taken, release = threading.Event(), threading.Event()
    sent = ActionsGitHub.enqueue

    def held(self: Any, *args: Any) -> Any:
        entry = sent(self, *args)
        if taken.is_set():  # a later enqueue (a retry's) is answered at once
            return entry
        taken.set()  # GitHub took the observer's; its look saves nothing until released
        release.wait(60)
        return entry

    async def play(k: Any, fake: Any, pull: Any, observe: Any, settled: Any) -> Any:
        await settled()
        assert pull.queued is None and _enqueues(fake) == 0  # still calculating mergeability
        look = asyncio.ensure_future(observe())
        try:
            while not taken.is_set():
                await asyncio_sleep()
            fake.eject(fake.repos[REPO], pull, "MANUAL")  # an operator removes it
            for _ in range(4):
                if _item_states(k.fakes)[-1:] == ["escalated"] or _enqueues(fake) > 1:
                    break
                await k.clock.advance(timedelta(minutes=31))
                for _ in range(40):
                    if _item_states(k.fakes)[-1:] == ["escalated"] or _enqueues(fake) > 1:
                        break
                    await asyncio_sleep()
        finally:
            release.set()
        assert await look is None  # the observer's late save sends nothing
        assert _enqueues(fake) == 1 and pull.queued is None  # never enqueued again
        return None

    ActionsGitHub.enqueue = held  # type: ignore[method-assign,assignment]
    try:
        _, fakes, _ = _queue_flow(play, computing=1)
    finally:
        ActionsGitHub.enqueue = sent  # type: ignore[method-assign]
    assert len(_dispatches(fakes)) == 2, fakes.calls_for("merging")
    states = _item_states(fakes)
    assert states[states.index("merging") :] == ["merging", "merging", "decision", "escalated"]
    assert fakes.questions and fakes.questions[-1].get("cause") == "no-progress"
    assert "MANUAL" in str(fakes.questions[-1])


@requires_postgres
def test_a_partial_enqueue_answer_never_lets_a_retry_re_enqueue_a_removed_head() -> None:
    """CASE 2, a partial GraphQL answer (review run 6 finding 0, round 2): GitHub takes the
    observer's enqueue and answers it with a field error beside the `enqueuePullRequest` it
    answered. That is no refusal, so the head's saved enqueue is kept. An operator removes the
    head; the limit's retry, in a new dispatch, sends no second enqueue for the same SHA, and
    the item reaches a person (no-progress)."""
    from tests.test_github_contract import REPO, _item_states, _queue_flow, asyncio_sleep

    error = {
        "type": "FORBIDDEN",
        "path": ["enqueuePullRequest", "mergeQueueEntry", "headCommit"],
        "message": "Resource not accessible by integration",
    }

    async def play(k: Any, fake: Any, pull: Any, observe: Any, settled: Any) -> Any:
        await settled()
        assert pull.queued is None and _enqueues(fake) == 0  # still calculating mergeability
        fake.partial_enqueues.append([error])
        with pytest.raises(GitHubError) as raised:  # the partial answer: no refusal
            await observe()
        assert raised.value.status == 0
        assert _enqueues(fake) == 1 and pull.queued is not None  # GitHub took it
        fake.eject(fake.repos[REPO], pull, "MANUAL")  # an operator removes it
        for _ in range(4):
            if _item_states(k.fakes)[-1:] == ["escalated"] or _enqueues(fake) > 1:
                break
            await k.clock.advance(timedelta(minutes=31))
            for _ in range(40):
                if _item_states(k.fakes)[-1:] == ["escalated"] or _enqueues(fake) > 1:
                    break
                await asyncio_sleep()
        assert _enqueues(fake) == 1 and pull.queued is None  # never enqueued again
        return None

    _, fakes, _ = _queue_flow(play, computing=1)
    assert len(_dispatches(fakes)) == 2, fakes.calls_for("merging")
    states = _item_states(fakes)
    assert states[states.index("merging") :] == ["merging", "merging", "decision", "escalated"]
    assert fakes.questions and fakes.questions[-1].get("cause") == "no-progress"
    assert "MANUAL" in str(fakes.questions[-1])


@requires_postgres
@pytest.mark.parametrize("order", ["answer-after-expiry", "retry-while-pending"])
def test_a_pending_partial_enqueue_answer_never_lets_a_retry_re_enqueue_a_removed_head(
    order: str,
) -> None:
    """CASE 2 at the GitHub boundary (review run 6 finding 0, round 4): GitHub takes the
    observer's enqueue and its answer is still on its way while an operator removes the head
    and the merging stay's dispatch expires. The answer, when it lands, is partial as GitHub's
    schema gives it (a field error in the nullable `headCommit`, the payload present): no
    refusal, so the head's saved enqueue is kept. Whether that answer is handled before the new
    dispatch reads GitHub (`answer-after-expiry`) or after its retry (`retry-while-pending`),
    the new dispatch sends no second enqueue for the same SHA and the item reaches a person
    with the manual removal named (no-progress)."""
    import threading

    from tests.test_github_contract import REPO, _item_states, _queue_flow, asyncio_sleep

    error = {
        "type": "FORBIDDEN",
        "path": ["enqueuePullRequest", "mergeQueueEntry", "headCommit"],
        "message": "Resource not accessible by integration",
    }
    taken, release = threading.Event(), threading.Event()
    answers: list[Any] = []

    def ended(k: Any, fake: Any) -> bool:
        return _item_states(k.fakes)[-1:] == ["escalated"] or _enqueues(fake) > 1

    async def until_ended(k: Any, fake: Any) -> None:
        for _ in range(4):
            if ended(k, fake):
                break
            await k.clock.advance(timedelta(minutes=31))
            for _ in range(40):
                if ended(k, fake):
                    break
                await asyncio_sleep()

    async def play(k: Any, fake: Any, pull: Any, observe: Any, settled: Any) -> Any:
        await settled()
        assert pull.queued is None and _enqueues(fake) == 0  # still calculating mergeability
        fake.partial_enqueues.append([error])
        fake.held_enqueue = (taken, release)
        look = asyncio.ensure_future(observe())
        try:
            while not taken.is_set():
                await asyncio_sleep()
            assert _enqueues(fake) == 1 and pull.queued is not None  # GitHub took it
            fake.eject(fake.repos[REPO], pull, "MANUAL")  # an operator removes it
            if order == "answer-after-expiry":
                # The dispatch expires; whatever runs after it waits at GitHub until the
                # observer's pending answer has landed and been handled.
                fake.gate = gate = threading.Event()
                expiry = asyncio.ensure_future(k.clock.advance(timedelta(minutes=31)))
                for _ in range(200):
                    if fake.gated:
                        break
                    await asyncio_sleep()
                assert fake.gated, "nothing ran after the dispatch expired"
                release.set()
                with pytest.raises(GitHubError) as raised:  # partial: no refusal
                    await look
                answers.append(raised.value.status)
                fake.gate = None
                gate.set()
                await expiry
            await until_ended(k, fake)
        finally:
            release.set()
            if fake.gate is not None:
                fake.gate.set()
        if order == "retry-while-pending":
            with pytest.raises(GitHubError) as raised:  # partial: no refusal
                await look
            answers.append(raised.value.status)
        assert _enqueues(fake) == 1 and pull.queued is None  # never enqueued again
        return None

    _, fakes, _ = _queue_flow(play, computing=1)
    assert answers == [0]
    assert len(_dispatches(fakes)) == 2, fakes.calls_for("merging")
    states = _item_states(fakes)
    assert states[states.index("merging") :] == ["merging", "merging", "decision", "escalated"]
    assert fakes.questions and fakes.questions[-1].get("cause") == "no-progress"
    assert "MANUAL" in str(fakes.questions[-1])
