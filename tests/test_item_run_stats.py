"""Acceptance (sy-item-run-keeps-job-stats, I99): a finished stay keeps its Job's stats.

CASE 1-3 run one item through the runtime harness (the real kernel service, worker and API) and
read `GET /items/{id}/runs`, as a reader would; so do the tests of a stay that ended before its
Job's result was read (its limit, a withdrawal, a request), where the collector keeps the stats.
CASE 4 hands a workflow the code before this change ran, with the outcome signals of its Jobs, to
the current code, which replays its whole history.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import pathlib
from collections.abc import Callable
from typing import Any

import pytest

from sortyard.engine import Recorded
from sortyard.engine.testing import local_engine
from sortyard.kernel import item as current_item
from sortyard.kernel.item import start_item
from sortyard.lane.jobs import RUNNING
from sortyard.lane.worker import job_name
from tests import item_pre_job_stats, kernel_db
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import VERIFY_TABLE, Service, World, drive, world
from tests.test_item_workflow import SILENT, Fakes, Kernel, replayed_to_the_end, serving, until
from tests.test_lane_worker import TENANT
from tests.test_two_party_audit_runs import _failover_chain, _lane, _second_pod, _statuses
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
    found = stays(w)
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


# A build stay that ends on its own soon after it began, so that its Job's result comes late.
_BUILD_LIMIT = 'limit = { by = "risk-tier", low = "30m", medium = "1h", high = "2h" }'
_BUILDING = f'[states.building]\nowner = "executor"\n{_BUILD_LIMIT}'
assert VERIFY_TABLE.count(_BUILDING) == 1
SHORT_BUILD = VERIFY_TABLE.replace(_BUILDING, _BUILDING.replace(_BUILD_LIMIT, 'limit = "10s"'))


def stays(w: World) -> list[dict[str, Any]]:
    reply = w.api.ws("GET", f"/items/{ITEM}/runs", "viewer")
    assert reply.status == 200, reply.body
    found: list[dict[str, Any]] = reply.body["items"]
    return found


def built(w: World) -> dict[str, Any]:
    """The item's first building stay."""
    return next(run for run in stays(w) if run["state"] == "building")


def the_job(w: World) -> str:
    """The Job of the item's first building stay."""
    return job_name(WS, ITEM, built(w)["dispatch"])


def said(stats: Any) -> str:
    """A build's result, as its worker writes it."""
    return json.dumps({"outcome": "built", "head": "a" * 40, "pushed": "a" * 40, "stats": stats})


async def building(w: World, service: Service) -> str:
    """The item taken to its build, whose Job is made and held; the Job's name."""
    w.held = {ITEM}
    assert w.admit(ITEM).status == 201
    await drive(w, service, lambda: w.states()[ITEM] == "building", "the build")
    name = the_job(w)
    await drive(w, service, lambda: name in w.cluster.names("job"), "the build's Job")
    return name


@requires_postgres
@pytest.mark.parametrize("ends", ["before-the-limit", "after-the-limit"])
def test_a_build_read_after_its_stays_limit_keeps_its_clean_stats(
    tmp_path: pathlib.Path, ends: str
) -> None:
    """The stay reaches its limit before the observer sees the result: the Job had ended by then
    (the next dispatch's launch collects it), or its push still ran (a later look does)."""
    junk = {"note": "free text", "tool_calls": 1.5}

    async def scenario() -> None:
        async with world(tmp_path, adopted=SHORT_BUILD) as w:
            service = Service(w)
            try:
                name = await building(w, service)
                if ends == "before-the-limit":
                    w.cluster.finish(name, said({**BUILD, **junk}))
                else:
                    w.cluster.finish(name, "", running=("push",))
                while built(w)["left_at"] is None:  # no look of the observer meanwhile
                    await asyncio.sleep(0.1)
                if ends == "after-the-limit":
                    assert "stats" not in built(w)["detail"]
                    w.cluster.finish(name, said({**BUILD, **junk}))
                    gone = lambda: name not in w.cluster.names("job")  # noqa: E731
                    await drive(w, service, gone, "the late Job collected")
                else:
                    while name in w.cluster.names("job"):
                        await asyncio.sleep(0.1)
                assert built(w)["detail"]["stats"] == BUILD
                assert [r["sequence"] for r in stays(w) if "stats" in r["detail"]] == [
                    built(w)["sequence"]
                ]
            finally:
                await service.kill()

    asyncio.run(asyncio.wait_for(scenario(), 240))


@requires_postgres
@pytest.mark.parametrize("stats", [BUILD, None])
def test_a_build_that_ends_after_its_item_was_withdrawn_keeps_its_stats(
    tmp_path: pathlib.Path, stats: dict[str, int] | None
) -> None:
    async def scenario() -> None:
        async with world(tmp_path) as w:
            service = Service(w)
            try:
                name = await building(w, service)
                w.cluster.finish(name, "", running=("push",))
                asked = {"answer": "withdraw", "reason": "not wanted any more"}
                assert w.api.ws("POST", f"/items/{ITEM}/requests", "operator", asked).status == 202
                await drive(w, service, lambda: w.states()[ITEM] == "withdrawn", "the withdrawal")
                w.cluster.finish(name, said(stats))
                gone = lambda: name not in w.cluster.names("job")  # noqa: E731
                await drive(w, service, gone, "the late Job collected")
                assert kept(stays(w)) == ({} if stats is None else {"building": stats})
            finally:
                await service.kill()

    asyncio.run(scenario())


@requires_postgres
def test_a_stay_a_request_interrupted_has_its_stats_once_on_the_run_that_ended_it(
    tmp_path: pathlib.Path,
) -> None:
    """A request answered resume splits the build's stay in two runs of one dispatch: the Job's
    stats are on the one its outcome ended, though the collector read the Job before."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            service = Service(w)
            try:
                name = await building(w, service)
                w.cluster.finish(name, said(BUILD))
                asked = {"answer": "resume", "reason": "carry on"}
                assert w.api.ws("POST", f"/items/{ITEM}/requests", "operator", asked).status == 202
                while [run["state"] for run in stays(w)].count("building") < 2:
                    await asyncio.sleep(0.05)
                await service.collect_pass()
                await drive(w, service, lambda: w.states()[ITEM] != "building", "the build's end")
                runs_ = [run for run in stays(w) if run["state"] == "building"]
                assert len({run["dispatch"] for run in runs_}) == 1
                assert [run["detail"].get("stats") for run in runs_] == [None, BUILD]
            finally:
                await service.kill()

    asyncio.run(asyncio.wait_for(scenario(), 240))


@requires_postgres
def test_only_the_last_job_of_a_dispatch_gives_its_stay_its_stats() -> None:
    """Dispatch 1 ran again on two more credentials: when its stay is over, its first Job and
    the next are collected without their stats, the last one with them."""
    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            late: list[Any] = []
            launcher._late_stats = lambda *said, late=late: late.append(said)
            assert launcher.launch(stay(1)) is None
            chain = _failover_chain(w, launcher, stay, job_name(TENANT, "ITEM-1", 1), 2)
            w.cluster.finish(chain[0], json.dumps({"outcome": "capacity", "stats": REVIEW}))
            w.cluster.finish(chain[2], "", running=("push",))
            assert launcher.launch(stay(2)) is None
            assert late == [] and launcher._jobs.get(chain[1]) is None
            w.cluster.finish(chain[2], said(BUILD))
            launcher.observe(stay(2))
            assert late == [(TENANT, "ITEM-1", 1, 2, BUILD)]


FAILED = {"turns": 2, "input_tokens": 9_000, "output_tokens": 80, "duration_ms": 4_000}


@requires_postgres
@pytest.mark.parametrize("replacement", ["running", "not-made-yet"])
@pytest.mark.parametrize("stats", [BUILD, None])
def test_a_replacement_pods_result_gives_the_ended_stay_its_stats(
    tmp_path: pathlib.Path, replacement: str, stats: dict[str, int] | None
) -> None:
    """The build's first pod failed, reporting stats, and the item is withdrawn while the Job's
    replacement pod runs, or before it is made. The runs show no stats until the replacement
    has succeeded, then its own: never the failed pod's, though the replacement reports none."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            service = Service(w)
            try:
                name = await building(w, service)
                crashed = {"outcome": "failed", "reason": "the agent crashed", "stats": FAILED}
                w.cluster.finish(name, json.dumps(crashed), exit_code=1)
                first = w.cluster._pod_of(name)
                running = {"running": {"startedAt": "2026-01-01T00:00:00Z"}}
                status = {"phase": "Running", **_statuses(first, push=running)}
                w.cluster.objects[("job", name)]["status"] = {"active": 1}
                if replacement == "running":
                    _second_pod(w, name, "b", status)
                asked = {"answer": "withdraw", "reason": "not wanted any more"}
                assert w.api.ws("POST", f"/items/{ITEM}/requests", "operator", asked).status == 202
                await drive(w, service, lambda: w.states()[ITEM] == "withdrawn", "the withdrawal")
                for _ in range(2):
                    await service.run_pass()
                    await service.collect_pass()
                assert name in w.cluster.names("job") and kept(stays(w)) == {}
                if replacement == "not-made-yet":
                    _second_pod(w, name, "b", status)
                done = {"terminated": {"exitCode": 0, "message": said(stats)}}
                second = w.cluster.objects[("pod", f"{first['metadata']['name']}-b")]
                second["status"] = {"phase": "Succeeded", **_statuses(first, push=done)}
                w.cluster.objects[("job", name)]["status"] = {
                    "succeeded": 1,
                    "conditions": [{"type": "Complete", "status": "True"}],
                }
                gone = lambda: name not in w.cluster.names("job")  # noqa: E731
                await drive(w, service, gone, "the late Job collected")
                assert kept(stays(w)) == ({} if stats is None else {"building": stats})
            finally:
                await service.kill()

    asyncio.run(asyncio.wait_for(scenario(), 240))


@requires_postgres
@pytest.mark.parametrize("stats", [BUILD, None])
def test_an_earlier_attempt_collected_after_the_last_was_deleted_gives_no_stats(
    tmp_path: pathlib.Path, stats: dict[str, int] | None
) -> None:
    """The build ran out of capacity and went on in a second Job of its dispatch. The item is
    withdrawn; the last Job is collected and deleted first, while the first one's log is not
    drained yet. Collected later, the first Job does not give the stay its stats."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            service = Service(w)
            try:
                name = await building(w, service)
                w.cluster.finish(name, "", running=("push",))
                last = f"{name}-f1"
                _failover_job(w, name, last)
                capacity = json.dumps({"outcome": "capacity", "stats": REVIEW})
                asked = {"answer": "withdraw", "reason": "not wanted any more"}
                assert w.api.ws("POST", f"/items/{ITEM}/requests", "operator", asked).status == 202
                await drive(w, service, lambda: w.states()[ITEM] == "withdrawn", "the withdrawal")
                w.cluster.finish(last, said(stats))
                gone = lambda: last not in w.cluster.names("job")  # noqa: E731
                await drive(w, service, gone, "the last Job collected")
                expected = {} if stats is None else {"building": stats}
                assert name in w.cluster.names("job") and kept(stays(w)) == expected
                w.cluster.finish(name, capacity)
                gone = lambda: name not in w.cluster.names("job")  # noqa: E731
                await drive(w, service, gone, "the first Job collected")
                assert kept(stays(w)) == expected
            finally:
                await service.kill()

    asyncio.run(asyncio.wait_for(scenario(), 240))


@requires_postgres
def test_a_job_that_ended_while_it_was_read_is_not_deleted_before_its_stats_are_kept() -> None:
    """The Job is read as active, then its pod as ended (it ended between the two reads): it is
    kept, and deleted by a later look, which has read its result as its last and kept its stats."""
    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            late: list[Any] = []
            launcher._late_stats = lambda *said, late=late: late.append(said)
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.finish(name, said(BUILD))
            jobs, read = launcher._jobs, launcher._jobs.results
            jobs.results = lambda job, read=read: dataclasses.replace(read(job), phase=RUNNING)
            assert launcher.release(TENANT, "ITEM-1", name) is False
            assert late == [] and jobs.get(name) is not None
            jobs.results = read
            assert launcher.release(TENANT, "ITEM-1", name) is True
            assert late == [(TENANT, "ITEM-1", 1, 0, BUILD)] and jobs.get(name) is None


def _failover_job(w: World, first: str, name: str) -> None:
    """The Job `name` that took the dispatch over from its Job `first`, as the launcher makes it:
    the same labels, its own uid, with a pod of its own still running."""
    job = copy.deepcopy(w.cluster.objects[("job", first)])
    pod = copy.deepcopy(w.cluster._pod_of(first))
    uid = f"{job['metadata']['uid']}-f1"
    job["metadata"] |= {"name": name, "uid": uid}
    pod["metadata"] |= {"name": f"{name}-pod", "uid": f"{pod['metadata']['uid']}-f1"}
    pod["metadata"]["ownerReferences"][0] |= {"name": name, "uid": uid}
    pod["metadata"]["labels"] = {
        key: name if value == first else value for key, value in pod["metadata"]["labels"].items()
    }
    w.cluster.objects[("job", name)] = job
    w.cluster.objects[("pod", f"{name}-pod")] = pod


def test_case_4_a_workflow_started_before_this_change_replays_the_same() -> None:
    """Built and reviewed under the release before this change, each Job's outcome a signal
    without stats, as that release's observer sent it (the first build's one its state does not
    take, so it was dispatched again). A new worker on the current code replays that history: the
    engine accepts it, no step runs again and no transition is recorded anew or altered."""
    silent = ("building", "building", "reviewing", "merging")
    fakes = Fakes(script={f"OLD/{state}": [SILENT] * silent.count(state) for state in silent})
    old = item_pre_job_stats

    async def scenario() -> tuple[list[Any], Recorded, Recorded, Recorded]:
        async with local_engine() as local:
            engine = local.engine
            kernel = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved

            async def job_said(state: str, outcome: str, **detail: Any) -> None:
                dispatch = fakes.calls_for(state)[-1]["dispatch"]
                await old.send_outcome(
                    engine,
                    identifier,
                    state=state,
                    outcome=outcome,
                    detail=detail,
                    dispatch=dispatch,
                    job_ended=True,
                )

            async with serving(engine, fakes, old):
                identifier = await start_item(engine, "OLD", tenant="acme", table=verify_table())
                await kernel.idle_in(identifier, "building")
                await job_said("building", "approved")
                await until(lambda: _calls(fakes, "building"), lambda n: n == 2, "the second build")
                await kernel.idle_in(identifier, "building")
                await job_said("building", "built", head="a" * 40)
                await kernel.idle_in(identifier, "reviewing")
                await job_said("reviewing", "approved", head="a" * 40)
                before = await kernel.idle_in(identifier, "merging")
            recorded = copy.deepcopy(fakes.events)
            calls = len(fakes.calls)
            async with serving(engine, fakes, current_item):
                # Any pass makes the new worker replay the history: a signal the workflow passes
                # over, then the merge.
                await old.send_outcome(engine, identifier, state="checking", outcome="green")
                replayed = await until(
                    lambda: engine.recorded(identifier),
                    lambda r: r.defect is not None or (r.idle and len(r.signals) == 4),
                    "the replay",
                )
                assert fakes.events == recorded and len(fakes.calls) == calls
                await old.send_outcome(engine, identifier, state="merging", outcome="merged")
                return recorded, before, replayed, await replayed_to_the_end(engine, identifier)

    recorded, before, replayed, ended = asyncio.run(scenario())
    assert len(before.signals) == 3  # the Jobs' outcomes are in the history replayed
    assert (replayed.status, replayed.defect) == ("running", None)
    assert replayed.finished_steps == before.finished_steps
    assert (ended.status, ended.defect) == ("completed", None)
    assert fakes.events[:-1] == recorded and fakes.events[-1]["state"] == "merged"
    assert all("left_detail" not in event for event in fakes.events)


async def _calls(fakes: Fakes, state: str) -> int:
    return len(fakes.calls_for(state))
