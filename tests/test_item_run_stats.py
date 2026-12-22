"""Acceptance (sy-item-run-keeps-job-stats, I99): a finished stay keeps its Job's stats.

CASE 1-3 run one item through the runtime harness (the real kernel service, worker and API) and
read `GET /items/{id}/runs`, as a reader would. CASE 4 hands a workflow the code before this
change ran to the current code, which replays its whole history.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Callable
from typing import Any

from sortyard.engine import Recorded
from sortyard.engine.testing import local_engine
from sortyard.kernel import item as current_item
from sortyard.kernel.item import send_outcome, start_item
from tests import item_pre_person_stop
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
from tests.test_item_workflow import SILENT, Fakes, Kernel, replayed_to_the_end, serving
from tests.verify_table import verify_table

ITEM = "STATS-1"
HAPPY = ["admitted", "preflight", "building", "checking", "reviewing", "merging", "merged"]
BUILD = {"turns": 12, "input_tokens": 120_000, "output_tokens": 3_400, "duration_ms": 61_000}
REVIEW = {"turns": 5, "input_tokens": 40_000, "output_tokens": 900, "duration_ms": 22_000}


def merged_runs(tmp_path: pathlib.Path, stats: Callable[[str], Any]) -> list[dict[str, Any]]:
    """The stays the API gives of an item taken to merged, each Job's result carrying
    `stats(mode)` as its stats (None: no stats)."""

    def ends(
        brief: dict[str, Any], text: str, status: int, messages: dict[str, str]
    ) -> tuple[str, int, dict[str, str]]:
        *before, last = text.split("\n")
        result = json.loads(last)
        result.pop("stats", None)
        if (said := stats(brief["mode"])) is not None:
            result["stats"] = said
        return "\n".join([*before, json.dumps(result)]), status, messages

    async def scenario() -> list[dict[str, Any]]:
        async with world(tmp_path) as w:
            w.ends = ends
            assert w.admit(ITEM).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states()[ITEM] == "merged", "the merge")
            finally:
                await service.kill()
            return runs(w)

    return asyncio.run(scenario())


def runs(w: World) -> list[dict[str, Any]]:
    reply = w.api.ws("GET", f"/items/{ITEM}/runs", "viewer")
    assert reply.status == 200, reply.body
    found: list[dict[str, Any]] = reply.body["items"]
    assert [run["state"] for run in found] == HAPPY
    return found


def kept(found: list[dict[str, Any]]) -> dict[str, Any]:
    """The stats of each stay that has the key, by state."""
    return {run["state"]: run["detail"]["stats"] for run in found if "stats" in run["detail"]}


@requires_postgres
def test_case_1_a_build_and_a_review_each_keep_their_own_stats(tmp_path: pathlib.Path) -> None:
    said = {"build": BUILD, "review": REVIEW}
    assert kept(merged_runs(tmp_path, said.get)) == {"building": BUILD, "reviewing": REVIEW}


@requires_postgres
def test_case_2_only_the_clean_stats_are_kept(tmp_path: pathlib.Path) -> None:
    junk = {"note": "free text", "cost_usd": 2, "tool_calls": 1.5, "compactions": "3"}
    junk |= {"cache_read_tokens": -1, "max_turns": True}
    said = {"build": {**BUILD, **junk}, "review": junk}
    assert kept(merged_runs(tmp_path, said.get)) == {"building": BUILD}


@requires_postgres
def test_case_3_a_result_without_stats_leaves_no_key(tmp_path: pathlib.Path) -> None:
    found = merged_runs(tmp_path, lambda mode: None)  # merged, by the same path (`runs`)
    assert kept(found) == {}


def test_case_4_a_workflow_started_before_this_change_replays_the_same() -> None:
    """Run to its merge under a release before this change, then handed to a new worker on the
    current code: the engine accepts the replay and no transition is recorded anew or altered."""
    fakes = Fakes(script={"OLD/merging": [SILENT]})

    async def scenario() -> tuple[list[Any], Recorded]:
        async with local_engine() as local:
            engine = local.engine
            before = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            async with serving(engine, fakes, item_pre_person_stop):
                identifier = await start_item(engine, "OLD", tenant="acme", table=verify_table())
                await before.idle_in(identifier, "merging")
            recorded = [dict(event) for event in fakes.events]
            async with serving(engine, fakes, current_item):
                await send_outcome(engine, identifier, state="merging", outcome="merged")
                return recorded, await replayed_to_the_end(engine, identifier)

    recorded, ended = asyncio.run(scenario())
    assert (ended.status, ended.defect) == ("completed", None)
    assert fakes.events[:-1] == recorded and fakes.events[-1]["state"] == "merged"
    assert all("left_detail" not in event for event in fakes.events)
