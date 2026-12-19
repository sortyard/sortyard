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
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel import item as current_item
from sortyard.kernel.item import MERGE_QUEUE, QUEUED_OUTCOME, send_outcome, start_item
from sortyard.kernel.states import shipped
from tests import item_pre_merge_queue
from tests.test_item_workflow import SILENT, Fakes, Kernel, replayed_to_the_end, serving

H = "a" * 40


async def _replay(engine: Any, identifier: str, code: Any) -> str | None:
    """Replay the workflow's recorded history under `code` (a module with `register`), as a
    worker of that release would on a rollback; the replay's failure, or None."""
    from temporalio.worker import Replayer, UnsandboxedWorkflowRunner

    from sortyard.engine import Registry
    from sortyard.engine import _temporal as engine_module

    async def run() -> str | None:
        history = await engine._client.get_workflow_handle(identifier).fetch_history()
        states = [*shipped().states.values()]
        owners = {s.owner: (lambda call: None) for s in states if s.owner is not None}
        registry = Registry()
        code.register(registry, owners=owners, decide=lambda q: None, record=lambda e: None)
        serving_code = engine_module._Serving(registry, ThreadPoolExecutor(1))

        class Replaying(dict):  # type: ignore[type-arg]
            """The replayer's own task queue serves `code`; a live worker's, its own."""

            def __missing__(self, key: str) -> Any:
                return serving_code

        kept = engine_module._SERVING
        engine_module._SERVING = Replaying(kept)
        try:
            replayer = Replayer(
                workflows=[engine_module._SortyardWorkflow],
                workflow_runner=UnsandboxedWorkflowRunner(),
            )
            result = await replayer.replay_workflow(history, raise_on_replay_failure=False)
        finally:
            engine_module._SERVING = kept
        return None if result.replay_failure is None else str(result.replay_failure)

    return await run()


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
