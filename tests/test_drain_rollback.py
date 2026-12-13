"""Rollback across the operator drain (sy-operator-drain, 2ce15d9d; estate-gitops#392 review).

A held stay records a different history: after the held reply the workflow waits for the resume
signal (or `drain.LOOK_AGAIN`) and asks its owner again, where the code before the drain
(`tests/item_pre_drain.py`, 7c5ba0d8) went on to wait for an outcome. That code cannot replay such
a history, and it does not read `sortyard.drain` either. So 2ce15d9d is a rollback floor, under
one condition only, which these tests hold the code to:

- an item that was never held records exactly the history the code before recorded, so a
  rollback replays it (the drain adds nothing to a history unless a reply is held);
- an item recorded by the code before replays under the current code (the usual forward case);
- an item that was held does not replay under the code before: below the floor, first resume any
  drain, then withdraw the open items that were open while one was in force, and admit them again
  after (estate-gitops sortyard-onprem/README.md, Rollback).
"""

from __future__ import annotations

import asyncio
from typing import Any

from sortyard.engine import Recorded
from sortyard.engine.testing import local_engine
from sortyard.kernel import drain
from sortyard.kernel import item as current_item
from sortyard.kernel.item import send_outcome, start_item
from tests import item_pre_drain
from tests.test_item_workflow import SILENT, Fakes, Kernel, replayed_to_the_end, serving, until
from tests.verify_table import verify_table


def _run(first: Any, then: Any, fakes: Fakes, item: str, *, held: bool = False) -> Recorded:
    """Run `item` under `first` to its merge, then hand it to `then` (a new worker, which replays
    the whole history) and report the merge: what the engine recorded at the end."""

    async def scenario() -> Recorded:
        async with local_engine() as local:
            engine = local.engine
            kernel = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            async with serving(engine, fakes, first):
                identifier = await start_item(engine, item, tenant="acme", table=verify_table())
                if held:
                    await until(
                        lambda: asyncio.sleep(0, len(fakes.calls_for("building"))),
                        lambda n: n >= 1,
                        "the held build",
                    )
                    await engine.signal(identifier, drain.RESUME_SIGNAL, {"kind": "resume"})
                await kernel.idle_in(identifier, "merging")
            async with serving(engine, fakes, then):
                await send_outcome(engine, identifier, state="merging", outcome="merged")
                return await replayed_to_the_end(engine, identifier)

    return asyncio.run(scenario())


def test_an_item_never_held_replays_under_the_code_before_the_drain() -> None:
    fakes = Fakes(script={"CLEAN/merging": [SILENT]})
    ended = _run(current_item, item_pre_drain, fakes, "CLEAN")
    assert (ended.status, ended.defect) == ("completed", None)
    assert [e["state"] for e in fakes.events if e["item"] == "CLEAN"][-1] == "merged"


def test_an_item_from_the_code_before_replays_under_the_current_code() -> None:
    fakes = Fakes(script={"OLD/merging": [SILENT]})
    ended = _run(item_pre_drain, current_item, fakes, "OLD")
    assert (ended.status, ended.defect) == ("completed", None)


def test_an_item_held_by_a_drain_does_not_replay_under_the_code_before_it() -> None:
    """The floor's condition: the held stay's history (its resume wait and the second ask) is
    not one the code before can replay, so the item must be withdrawn before a rollback."""
    fakes = Fakes(script={"HELD/building": [drain.held()], "HELD/merging": [SILENT]})
    ended = _run(current_item, item_pre_drain, fakes, "HELD", held=True)
    assert len(fakes.calls_for("building")) == 2, "held once, then asked again after resume"
    assert ended.defect is not None, (ended.status, ended.defect)
