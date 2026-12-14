"""Acceptance (sy-operator-drain): an operator drain stops new worker Jobs until resume.

An operator starts a drain through the API with a reason (startDrain). From then on the kernel
makes no new worker Job in the workspace: Jobs already running finish and are collected, items
whose next stage would dispatch wait in their state (not failed, withdrawn or charged the
drained time against their stage limit), and getDrain says whether the workspace is quiet,
naming the Jobs that are not. Resume (resumeDrain) is a separate call with a reason; nothing
else ends a drain, not a restart nor an install. Both are audited with who, when and why, and
refused without a reason or to a role the decision policy does not grant.

Through the API, the real kernel service (its dispatch path, `sortyard.services.kernel.serve`)
and the strict cluster fake (tests/runtime_harness.py).
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any

import psycopg
import psycopg.conninfo
import pytest

from sortyard.kernel import drain as drain_kernel
from sortyard.kernel import policy, states
from sortyard.lane.jobs import BRIEF_KEY
from tests.api_harness import WS, Api, running_api
from tests.pg import Database, requires_postgres
from tests.runtime_harness import Service, World, world
from tests.worker_harness import DIGEST

REASON = "a worker pin installs in a quiet window"


@pytest.fixture(autouse=True)
def drain_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The installation has turned the drain on (chart drain.enabled)."""
    monkeypatch.setenv("SORTYARD_DRAIN_ENABLED", "true")


PASSES = 6  # passes of the observer that would dispatch a held stage, were it not held


def _start(w: World, role: str = "operator", reason: str | None = REASON) -> Any:
    return w.api.ws("POST", "/drain", role, {} if reason is None else {"reason": reason})


def _resume(w: World, role: str = "operator", reason: str | None = "the install is done") -> Any:
    return w.api.ws("POST", "/drain/resume", role, {} if reason is None else {"reason": reason})


def _drain(w: World) -> dict[str, Any]:
    reply = w.api.ws("GET", "/drain", "viewer")
    assert reply.status == 200, reply.body
    return dict(reply.body)


def _modes(w: World) -> dict[str, str]:
    """Each worker Job the cluster holds, by name: the mode its brief names."""
    found = {}
    for name in w.cluster.names("job"):
        data = (
            w.cluster.get("configmap", name).get("data")
            if name in w.cluster.names("configmap")
            else None
        )
        if data and BRIEF_KEY in data:
            found[name] = str(json.loads(data[BRIEF_KEY]).get("mode"))
    return found


def _jobs_of(w: World, mode: str) -> list[str]:
    return [name for name, of in _modes(w).items() if of == mode]


async def _turns(
    w: World, service: Service, done: Callable[[], bool], what: str, deadline: float = 120.0
) -> None:
    """Observer passes, log-collector passes and turns of the outside world until `done`."""
    until = time.monotonic() + deadline
    while not done():
        assert time.monotonic() < until, f"timed out waiting for {what}; states: {w.states()}"
        await service.run_pass()
        await service.collect_pass()
        await w.turn()


async def _passes(w: World, service: Service, n: int = PASSES) -> None:
    for _ in range(n):
        await service.run_pass()
        await service.collect_pass()
        await w.turn()


def _state(w: World, item: str = "ITEM-1") -> str | None:
    return w.states().get(item)


def _admit(w: World, item: str = "ITEM-1") -> None:
    reply = w.admit(item, needs=["secret:MODEL_API_KEY"])
    assert reply.status == 201, reply.body


def _log_drained(w: World, item: str = "ITEM-1") -> set[str]:
    """The Jobs of the item the log collector read to their end, after auditing them."""
    with w.connect() as conn:
        rows = conn.execute(
            "SELECT drained FROM sortyard.job_log WHERE workspace_id = %s AND item_id = %s",
            (WS, item),
        ).fetchall()
    return {str(job) for (drained,) in rows for job in drained}


def _no_failure(path: list[str]) -> None:
    for bad in ("decision", "escalated", "withdrawn", "waiting"):
        assert bad not in path, path


async def _held_review(w: World, service: Service) -> str:
    """ITEM-1 built while a drain is started over its running build: the build Job's name, once
    the item waits in reviewing with its build collected."""
    _admit(w)
    w.held.add("ITEM-1:build")  # the build Job runs on, not ended
    await _turns(w, service, lambda: bool(_jobs_of(w, "build")), "the build Job")
    (build,) = _jobs_of(w, "build")
    started = _start(w)
    assert started.status == 201, started.body
    assert started.body["drained"] is True and started.body["reason"] == REASON
    w.held.discard("ITEM-1:build")
    await _turns(w, service, lambda: _state(w) == "reviewing", "ITEM-1 to reviewing")
    return build


@requires_postgres
def test_case_1_a_drain_lets_the_running_job_finish_and_dispatches_nothing_new(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1. A drain started while an item is building: its running Job finishes and is
    collected, its next stage does not dispatch, and no worker Job is made until resume."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            service = Service(w)
            try:
                build = await _held_review(w, service)
                made = set(w.cluster.names("job"))
                await _passes(w, service)
                assert _state(w) == "reviewing"
                assert set(w.cluster.names("job")) <= made, "a Job was made during the drain"
                assert _jobs_of(w, "review") == []
                # The build was collected: its outcome taken (the item moved on) and its log
                # kept to its end; the workspace is quiet.
                drain = _drain(w)
                assert drain["drained"] is True and drain["quiet"] is True, drain
                assert build not in {j["job"] for j in drain["jobs"]}
                resumed = _resume(w)
                assert resumed.status == 200, resumed.body
                await _turns(w, service, lambda: bool(_jobs_of(w, "review")), "the review Job")
                await _turns(w, service, lambda: _state(w) == "merged", "ITEM-1 merged")
            finally:
                await service.kill()
            _no_failure(w.path("ITEM-1"))

    asyncio.run(scenario())


@requires_postgres
def test_case_2_the_drain_read_is_quiet_only_once_no_job_is_active_or_collecting(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2. The read reports not quiet while a worker Job is active or collecting, naming
    it, and quiet once none is."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            service = Service(w)
            try:
                quiet = _drain(w)
                assert quiet["drained"] is False, quiet
                _admit(w)
                w.held.add("ITEM-1:build")
                await _turns(w, service, lambda: bool(_jobs_of(w, "build")), "the build Job")
                (build,) = _jobs_of(w, "build")
                assert _start(w).status == 201
                # Not looked at since the drain started: not quiet yet.
                assert _drain(w)["quiet"] is False
                await _passes(w, service, 2)
                drain = _drain(w)
                assert drain["quiet"] is False, drain
                assert {"job": build, "item": "ITEM-1", "state": "active"} in drain["jobs"]
                # The build ends: the kernel looks (observer passes, no collector pass yet) and
                # names it collecting, still not quiet. The look reads only: it marks nothing
                # of the Job collected (its log is not drained by it), so the collector still
                # audits its final results and reads its log to its end (R4).
                w.held.discard("ITEM-1:build")
                until = time.monotonic() + 120
                while not any(j["state"] == "collecting" for j in _drain(w)["jobs"]):
                    assert time.monotonic() < until, _drain(w)
                    await w.turn()
                    await service.run_pass()
                drain = _drain(w)
                assert drain["quiet"] is False, drain
                assert drain["jobs"] == [{"job": build, "item": "ITEM-1", "state": "collecting"}]
                assert build not in _log_drained(w), "the drain's look marked the Job collected"
                await _turns(w, service, lambda: _drain(w)["quiet"] is True, "a quiet workspace")
                assert _drain(w)["jobs"] == []
                assert build in _log_drained(w)  # audited and read to its end, then quiet
            finally:
                await service.kill()

    asyncio.run(scenario())


def _short_review_table() -> str:
    """The shipped table with a reviewing limit of 20 seconds."""
    text = states.shipped_text()
    block = text.index("[states.reviewing]")
    at = text.index('limit = "30m"', block)
    return text[:at] + 'limit = "20s"' + text[at + len('limit = "30m"') :]


@requires_postgres
def test_case_3_a_held_item_is_not_failed_nor_charged_the_drained_time(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 3. An item held by the drain past its stage limit is neither failed, withdrawn nor
    timed out; after resume it dispatches the stage it was waiting for."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=_short_review_table()) as w:
            service = Service(w)
            try:
                await _held_review(w, service)
                held_from = time.monotonic()
                while time.monotonic() - held_from < 40:  # twice the reviewing limit, drained
                    await _passes(w, service, 1)
                    await asyncio.sleep(1)
                assert _state(w) == "reviewing"
                assert _jobs_of(w, "review") == []
                assert _drain(w)["drained"] is True  # no limit ends a drain either
                assert _resume(w).status == 200
                await _turns(w, service, lambda: bool(_jobs_of(w, "review")), "the review Job")
                # The stay's deadline, as the runs API shows it (and the observer reads it), is
                # moved on by the time held: past the 20 s limit counted from its entry.
                reply = w.api.ws("GET", "/items/ITEM-1/runs", "viewer")
                assert reply.status == 200, reply.body
                review = [r for r in reply.body["items"] if r["state"] == "reviewing"][-1]
                entered = datetime.fromisoformat(review["entered_at"])
                deadline = datetime.fromisoformat(review["deadline"])
                assert deadline - entered > timedelta(seconds=40), review
                await _turns(w, service, lambda: _state(w) == "merged", "ITEM-1 merged")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            _no_failure(path)
            assert path.count("reviewing") == 1, path  # no retry: the limit did not pass

    asyncio.run(scenario())


def _first_dispatched(w: World, items: list[str]) -> list[str]:
    """The items in the order they left the queue (their first transition out of admitted)."""
    with w.connect() as conn:
        rows = conn.execute(
            "SELECT object_id FROM sortyard.event WHERE workspace_id = %s"
            " AND object_id = ANY(%s) AND doc -> 'transition' ->> 'from' = 'admitted'"
            " ORDER BY seq",
            (WS, items),
        ).fetchall()
    seen: list[str] = []
    for (item,) in rows:
        if item not in seen:
            seen.append(item)
    return seen


def _install(w: World) -> None:
    """An install's migration Job, run again on the database (as an upgrade runs it)."""
    name = str(psycopg.conninfo.conninfo_to_dict(w.api.conninfo)["dbname"])
    done = Database(name).migrate()
    assert done.returncode == 0, done.stderr


@requires_postgres
def test_case_4_resume_dispatches_waiting_items_in_order_and_only_resume_ends_it(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 4. Resume, with a reason, makes waiting items dispatch again in their usual order
    (the queue's: ITEM-A, admitted first, then ITEM-B); a restart and an install leave the
    drain in place, as does every stage limit passing meanwhile (it has none of its own)."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            service = Service(w)
            try:
                # The lane's two slots are taken by two items building; two more wait queued.
                for item in ("ITEM-C", "ITEM-D"):
                    w.held.add(f"{item}:build")
                    _admit(w, item)
                await _turns(w, service, lambda: len(_jobs_of(w, "build")) == 2, "two builds")
                _admit(w, "ITEM-A")
                _admit(w, "ITEM-B")
                queued = {"ITEM-A": "admitted", "ITEM-B": "admitted"}
                await _turns(w, service, lambda: queued.items() <= w.states().items(), "two queued")
                assert _start(w).status == 201
                w.held.clear()
                await _turns(
                    w,
                    service,
                    lambda: {w.states()[i] for i in ("ITEM-C", "ITEM-D")} == {"reviewing"},
                    "both builds collected",
                )
                await service.kill()
                _install(w)
                service = Service(w)
                await _passes(w, service)
                assert _drain(w)["drained"] is True
                assert _jobs_of(w, "review") == [] and len(_jobs_of(w, "build")) <= 2
                assert queued.items() <= w.states().items()
                refused = _resume(w, reason=None)
                assert refused.status == 422, refused.body
                assert _drain(w)["drained"] is True
                assert _resume(w).status == 200
                assert _drain(w)["drained"] is False
                await _turns(
                    w,
                    service,
                    lambda: set(w.states().values()) == {"merged"},
                    "every item merged",
                    deadline=200.0,
                )
            finally:
                await service.kill()
            assert _first_dispatched(w, ["ITEM-A", "ITEM-B"]) == ["ITEM-A", "ITEM-B"]
            for item in ("ITEM-A", "ITEM-B", "ITEM-C", "ITEM-D"):
                _no_failure(w.path(item))

    asyncio.run(scenario())


NEW_DIGEST = "sha256:" + "d4" * 32


def _new_release(w: World, tmp_path: pathlib.Path) -> None:
    """A worker pin install: the lane's images pinned to a new digest (the worker image is the
    CI image), and the install's migration Job run on the database. The kernel started after it
    runs the new release."""
    lane = tmp_path / "lanes" / "walwarden.toml"
    text = lane.read_text()
    assert text.count(DIGEST) == 2, text
    lane.write_text(text.replace(DIGEST, NEW_DIGEST))
    _install(w)


def _images(w: World, name: str) -> set[str]:
    pod = w.cluster.get("job", name)["spec"]["template"]["spec"]
    return {c["image"] for c in [*pod.get("initContainers", []), *pod["containers"]]}


@requires_postgres
def test_case_5_a_drain_outlives_a_kernel_restart_and_an_install(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 5. A drain started, then the kernel restarted on a newly installed release (its
    migrations run again, as a worker pin install does): still in force, and no worker Job is
    made until resume."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            service = Service(w)
            try:
                build = await _held_review(w, service)
                assert any(DIGEST in image for image in _images(w, build))
                made = set(w.cluster.names("job"))
                await service.kill()
                _new_release(w, tmp_path)
                service = Service(w)  # the new release's kernel
                await _passes(w, service)
                drain = _drain(w)
                assert drain["drained"] is True and drain["reason"] == REASON, drain
                assert set(w.cluster.names("job")) <= made
                assert _state(w) == "reviewing"
                assert _resume(w).status == 200
                await _turns(w, service, lambda: bool(_jobs_of(w, "review")), "the review Job")
                # The Job made after resume is the new release's: its pinned worker image.
                (review,) = _jobs_of(w, "review")
                images = _images(w, review)
                assert any(NEW_DIGEST in image for image in images), images
            finally:
                await service.kill()
            _no_failure(w.path("ITEM-1"))

    asyncio.run(scenario())


@requires_postgres
def test_case_7_an_item_admitted_during_a_drain_waits_until_resume(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 7. Admitting an item during a drain succeeds; it waits, dispatching nothing, until
    resume."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            assert _start(w).status == 201
            _admit(w)
            service = Service(w)
            try:
                await _passes(w, service)
                assert _state(w) == "planning"  # its first stage, whose probes are Jobs: held
                assert w.cluster.names("job") == []
                assert _resume(w).status == 200
                await _turns(w, service, lambda: bool(_jobs_of(w, "build")), "the build Job")
            finally:
                await service.kill()
            _no_failure(w.path("ITEM-1"))

    asyncio.run(scenario())


# --- CASE 6: audited, and refused without a reason or a granted role -----------------------


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def _audit(api: Api) -> list[dict[str, Any]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s"
            " AND doc -> 'object' ->> 'kind' = 'drain' ORDER BY recorded_at, doc ->> 'ts'",
            (WS,),
        ).fetchall()
    return [dict(row[0]) for row in rows]


def _validate_audit(entry: dict[str, Any]) -> None:
    """The entry's action is one the audit contract names (spec/audit-log.schema.json)."""
    schema = json.loads(
        (pathlib.Path(__file__).parent.parent / "spec/audit-log.schema.json").read_text()
    )
    assert entry["action"] in schema["properties"]["action"]["enum"], entry


def _without_drain_rules_for(role: str) -> str:
    rules = [
        r
        for r in tomllib.loads(policy.shipped_text())["rules"]
        if not (r.get("cause") == "drain" and r.get("role") == role)
    ]
    lines = ["version = 1"]
    for rule in rules:
        lines += ["", "[[rules]]", *(f"{k} = {json.dumps(v)}" for k, v in rule.items())]
    return "\n".join(lines) + "\n"


@requires_postgres
def test_case_6_start_and_resume_are_audited_and_refused_without_reason_or_grant(
    api: Api,
) -> None:
    """CASE 6. Start and resume appear in the audit with who, when and why; one without a
    reason, or by a role the decision policy does not grant, is refused, naming the cause."""
    bare = api.ws("POST", "/drain", "operator", {})
    assert bare.status == 422, bare.body
    assert "reason" in json.dumps(bare.body)
    blank = api.ws("POST", "/drain", "operator", {"reason": "  "})
    assert blank.status == 422, blank.body
    viewer = api.ws("POST", "/drain", "viewer", {"reason": REASON})
    assert viewer.status == 403, viewer.body
    assert _audit(api) == []

    started = api.ws("POST", "/drain", "operator", {"reason": REASON})
    assert started.status == 201, started.body
    again = api.ws("POST", "/drain", "operator", {"reason": REASON})
    assert again.status == 409, again.body
    # Resumed by another principal than the one that started it: each entry names its own.
    resumed = api.ws("POST", "/drain/resume", "admin", {"reason": "the install is done"})
    assert resumed.status == 200, resumed.body
    (start, resume) = _audit(api)
    assert start["reason"] == REASON and resume["reason"] == "the install is done"
    assert start["action"] == "create" and resume["action"] == "delete"  # the audit contract's
    for entry in (start, resume):
        assert entry["ts"] and entry["object"] == {"kind": "drain", "id": WS}
        _validate_audit(entry)
    # Who: each entry's own actor, the principal that made the call.
    assert start["actor"]["id"] == "op-operator", start
    assert resume["actor"]["id"] == "op-admin", resume

    # A policy that does not grant an operator the drain: refused, naming the policy and role.
    adopted = api.ws(
        "POST",
        "/definitions/decision-policy/versions",
        "admin",
        {"text": _without_drain_rules_for("operator"), "reason": "drains are an admin's"},
    )
    assert adopted.status == 201, adopted.body
    refused = api.ws("POST", "/drain", "operator", {"reason": REASON})
    assert refused.status == 403, refused.body
    assert refused.body["reason_code"] == "decision_policy", refused.body
    assert refused.body["roles"] == ["admin"], refused.body
    assert "start-drain" in refused.body["detail"] and "operator" in refused.body["detail"]
    assert api.ws("POST", "/drain", "admin", {"reason": REASON}).status == 201
    refused = api.ws("POST", "/drain/resume", "operator", {"reason": "done"})
    assert refused.status == 403 and refused.body["reason_code"] == "decision_policy"
    assert len(_audit(api)) == 3


# --- CASE 1: a start that returned is the dispatch boundary ----------------------------------


@requires_postgres
def test_case_1_a_start_waits_for_a_job_create_in_flight_and_none_lands_after_it(
    api: Api,
) -> None:
    """A worker Job create that read no drain (the kernel's gate, held around every launch,
    failover and probe create) finishes before startDrain returns; every create after it is
    refused. So no Job lands after a start's 201, nor after the read has said quiet."""
    gate = drain_kernel.gate(lambda: psycopg.connect(api.conninfo))
    creating, release = threading.Event(), threading.Event()
    landed: list[str] = []

    def create() -> None:
        with gate(WS):  # read: no drain; the Job's create runs under it
            creating.set()
            release.wait(10)
            landed.append("job")

    with ThreadPoolExecutor(2) as pool:
        made = pool.submit(create)
        assert creating.wait(10)
        start = pool.submit(_start_with, api)
        time.sleep(1.0)
        assert not start.done(), "the start returned while a create that read no drain ran"
        release.set()
        made.result(10)
        reply = start.result(10)
    assert reply.status == 201, reply.body
    assert landed == ["job"]
    with pytest.raises(drain_kernel.Drained), gate(WS):
        landed.append("after the start")  # pragma: no cover - refused
    assert landed == ["job"]
    assert api.ws("POST", "/drain/resume", "operator", {"reason": "done"}).status == 200
    with gate(WS):  # after resume a Job may be made again
        pass


def _start_with(api: Api) -> Any:
    return api.ws("POST", "/drain", "operator", {"reason": REASON})


# --- the scheduler: a drained workspace does not head a shared lane's ranking ----------------


@pytest.fixture
def kernel_connect() -> Iterator[Any]:
    from tests.kernel_db import database

    yield from database()


@requires_postgres
def test_case_4_a_drained_workspace_does_not_hold_a_shared_lanes_slot(
    kernel_connect: Any,
) -> None:
    """Two workspaces share a lane of one slot. The drained one's item was queued first, yet
    the other's item takes the free slot; after resume the drained item keeps its place and is
    granted the next slot."""
    from dataclasses import replace

    from sortyard.kernel.scheduler import Scheduler
    from tests.api_harness import OTHER_WS
    from tests.kernel_db import admitted, enter
    from tests.worker_harness import LANE

    one = replace(LANE, slots=1)
    lanes = {one.name: one}
    for tenant, item in ((WS, "OURS"), (OTHER_WS, "THEIRS")):
        admitted(kernel_connect, lanes, item, lane=one.name, tenant=tenant)
        enter(kernel_connect, item, "admitted", tenant=tenant)
    scheduler = Scheduler(kernel_connect, lanes)

    def ask(tenant: str, item: str) -> bool:
        call = {"tenant": tenant, "item": item, "state": "admitted", "dispatch": 1}
        return scheduler(call) is not None

    with kernel_connect() as conn:
        conn.execute(
            "INSERT INTO sortyard.drain (workspace_id, started_by, reason) VALUES (%s, %s, %s)",
            (WS, '{"kind": "operator", "id": "op-operator"}', REASON),
        )
    assert ask(OTHER_WS, "THEIRS"), "the drained workspace's item held the lane's slot"
    with kernel_connect() as conn:
        conn.execute("DELETE FROM sortyard.drain WHERE workspace_id = %s", (WS,))
        position = conn.execute(
            "SELECT position FROM sortyard.item WHERE workspace_id = %s AND id = 'OURS'", (WS,)
        ).fetchone()
        conn.execute(
            "DELETE FROM sortyard.item_slot WHERE workspace_id = %s AND item_id = 'THEIRS'",
            (OTHER_WS,),
        )
    assert position is not None
    assert ask(WS, "OURS")  # after resume, its place kept: granted the free slot


def test_a_drain_is_refused_until_the_installation_turns_it_on(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """estate-gitops#392 review: a held stay is a history the kernel before the drain cannot
    replay, so startDrain is refused (409 drain_disabled) until the chart's drain.enabled, set
    once the release an automatic rollback would go back to has the drain too."""
    monkeypatch.delenv("SORTYARD_DRAIN_ENABLED")
    refused = api.ws("POST", "/drain", "operator", {"reason": "an install"})
    assert refused.status == 409, refused.body
    assert refused.body["reason_code"] == "drain_disabled"
    monkeypatch.setenv("SORTYARD_DRAIN_ENABLED", "true")
    started = api.ws("POST", "/drain", "operator", {"reason": "an install"})
    assert started.status == 201, started.body
    assert api.ws("POST", "/drain/resume", "operator", {"reason": "done"}).status == 200
