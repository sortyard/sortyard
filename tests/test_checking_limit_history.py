"""Acceptance (sy-checking-limit-from-history, plan item C2, oddity #11): the checking limit.

- A repository whose required check takes about 30 minutes gets a checking limit above that
  with no lane setting: the CI adapter keeps what each completed run took (migration 0024), and
  admission works the limit of checking and checking-after-fix out from the latest runs, with
  a floor (the table's 10m) and a ceiling (the table's `running`, 3h).
- CI not started and CI still running are two waits: at the limit a run the provider reports in
  progress is answered `running`, and the stay is waited out up to the ceiling, not sent to the
  default at 10 minutes. A table without the key keeps the final limit (it replays unchanged).
- A head with no run started by the limit is probed as today (no check run started for head).
- A lane's explicit check-limit still wins (Rove's 150m keeps working).
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.engine import Registry
from sortyard.engine.blocking import BlockingEngine
from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel import states
from sortyard.kernel.item import (
    LIMIT_STATUS,
    RUNNING,
    register,
    send_outcome,
    start_item,
    workflow_id,
)
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.store import Items, longest_check
from sortyard.lane.github import NO_RUN, Check, CiAdapter, Target
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.pg import requires_postgres
from tests.test_definitions_pinning import SLOW_LANE, admit_ok
from tests.test_item_workflow import SILENT, Fakes, Kernel, kernel, one_timer, until
from tests.test_lane_github import REPO, call, world
from tests.worker_harness import LANE

SHIPPED = states.shipped()
TEN, CEILING = timedelta(minutes=10), timedelta(hours=3)
CI_STATES = ("checking", "checking-after-fix")


def limits(table: states.StateTable) -> dict[str, timedelta | None]:
    return {name: table.states[name].limit.duration for name in CI_STATES}  # type: ignore[union-attr]


# --- the table ---------------------------------------------------------------------------------


def test_the_shipped_tables_checks_have_a_floor_and_a_ceiling() -> None:
    for name in CI_STATES:
        state = SHIPPED.states[name]
        assert state.limit is not None and state.limit.duration == TEN
        assert state.running == CEILING
    # The key survives the record a workflow starts on; an older record reads back without it.
    again = states.from_record(states.to_record(SHIPPED))
    assert again.states["checking"].running == CEILING
    verify = states.from_record(states.to_record(states.load(_verify_text())))
    assert verify.states["checking"].running is None


def _verify_text() -> str:
    from tests.verify_table import verify_table_text

    return verify_table_text()


def test_running_is_a_probe_states_ceiling_no_shorter_than_its_limit() -> None:
    text = states.shipped_text()
    for bad in ('running = "5m"', 'running = "soon"', "running = 3"):
        broken = text.replace('running = "3h"', bad, 1)
        assert any("running" in error for error in states.errors(broken)), bad
    unprobed = text.replace('probe = true\nlimit = "10m"\nrunning', 'limit = "10m"\nrunning', 1)
    assert any("probe" in error for error in states.errors(unprobed))


def test_the_limit_from_history_is_the_longest_run_with_margin_between_floor_and_ceiling() -> None:
    assert limits(states.with_history_limit(SHIPPED, None)) == dict.fromkeys(CI_STATES, TEN)
    # About 30 minutes: half again, a whole minute, above the run.
    thirty = limits(states.with_history_limit(SHIPPED, 30 * 60 + 12))
    assert thirty == dict.fromkeys(CI_STATES, timedelta(minutes=46))
    # A quick check keeps the floor; one longer than the ceiling is capped there.
    assert limits(states.with_history_limit(SHIPPED, 90)) == dict.fromkeys(CI_STATES, TEN)
    assert limits(states.with_history_limit(SHIPPED, 5 * 3600)) == dict.fromkeys(CI_STATES, CEILING)
    # A table without the key (adopted before it) keeps its limits whatever the history.
    old = states.load(_verify_text())
    assert states.with_history_limit(old, 30 * 60).states["checking"].limit == (
        old.states["checking"].limit
    )


# --- admission ---------------------------------------------------------------------------------


@pytest.fixture
def starts() -> FakeStarts:
    return FakeStarts()


@pytest.fixture
def api(starts: FakeStarts) -> Iterator[Api]:
    kernel_ = handlers.Kernel({LANE.name: LANE, SLOW_LANE.name: SLOW_LANE}, starts)
    yield from running_api(kernel=kernel_)


def took(
    seconds: float, name: str = "test", run_id: int = 1, ended: datetime | None = None
) -> Check:
    """A completed run of `name` that ran `seconds`, ending an hour ago unless `ended`."""
    ended = ended or datetime.now(UTC) - timedelta(hours=1)
    started = (ended - timedelta(seconds=seconds)).isoformat()
    return Check(name, "completed", "success", ended.isoformat(), run_id, started)


@requires_postgres
def test_a_repository_whose_check_takes_30_minutes_gets_a_limit_above_that(
    api: Api, starts: FakeStarts
) -> None:
    """With no lane setting, an item of a repository whose required check took about 30
    minutes is admitted with checking and checking-after-fix limits above that; one of a
    repository with no kept run gets the floor."""
    admit_ok(api, "ITEM-0")
    assert limits(starts.tables["ITEM-0"]) == dict.fromkeys(CI_STATES, TEN)

    items = Items(lambda: psycopg.connect(api.conninfo, autocommit=True))
    items.record_durations(REPO, "main", "h1", [took(29 * 60, run_id=1), took(31 * 60, run_id=2)])
    items.record_durations(REPO, "main", "h1", [took(31 * 60, run_id=2)])  # kept once
    items.record_durations("other/repo", "main", "h2", [took(4 * 3600, run_id=3)])
    with psycopg.connect(api.conninfo) as conn:
        assert longest_check(conn, REPO, "main") == 31 * 60
        kept = conn.execute("SELECT count(*) FROM sortyard.check_run_duration").fetchone()
        assert kept is not None and kept[0] == 3

    assert LANE.check_limit is None
    admit_ok(api, "ITEM-1")
    got = limits(starts.tables["ITEM-1"])
    assert got == dict.fromkeys(CI_STATES, timedelta(minutes=47))  # 31m and half again
    assert all(TEN < limit <= CEILING for limit in got.values() if limit is not None)


@requires_postgres
def test_a_lanes_explicit_check_limit_still_wins(api: Api, starts: FakeStarts) -> None:
    """Rove's 150m: a lane's check-limit is the limit, whatever the history says."""
    items = Items(lambda: psycopg.connect(api.conninfo, autocommit=True))
    items.record_durations(REPO, "main", "h1", [took(31 * 60, run_id=7)])
    admit_ok(api, "ITEM-1", lane=SLOW_LANE.name)
    assert limits(starts.tables["ITEM-1"]) == dict.fromkeys(CI_STATES, timedelta(minutes=150))
    # Its ceiling is the table's 3h, whatever the history (sy-hung-ci-caught-in-an-hour).
    assert {n: starts.tables["ITEM-1"].states[n].running for n in CI_STATES} == dict.fromkeys(
        CI_STATES, CEILING
    )


def test_a_lanes_check_limit_wins_without_a_database_too() -> None:
    lane = SLOW_LANE
    assert lane.check_limit == timedelta(minutes=150)
    table = states.with_checking_limit(SHIPPED, lane.check_limit)
    assert limits(table) == dict.fromkeys(CI_STATES, timedelta(minutes=150))


# --- the CI adapter ----------------------------------------------------------------------------


def at_limit(state: str = "checking", running: bool = True, **detail: Any) -> dict[str, Any]:
    """The probe at a checking limit; `running`: of a stay with a ceiling (its call says so)."""
    outcomes = sorted(SHIPPED.states[state].next)
    asked = {**call(state, outcomes=outcomes, **detail), "cause": LIMIT_STATUS}
    return {**asked, "running": True} if running else asked


def test_at_the_limit_a_run_in_progress_is_running_and_no_run_is_probed_as_today() -> None:
    kept: list[tuple[str, list[Check]]] = []
    with world() as w:
        ci = CiAdapter(
            w.port,
            w.target_of,
            lambda: False,
            durations=lambda r, base, head, runs: kept.append((r, [*runs])),
        )
        w.fake.protect(w.repo, "main", ["test"])
        pull = w.open()
        # No run started for the head by the limit: as today, no check run started.
        none = ci.observe(at_limit())
        assert none.outcome == "output-unavailable"
        assert none.detail["finding"] == NO_RUN + pull.head
        # A run the provider reports in progress is not late.
        w.fake.check(w.repo, pull.head, "test", None)
        late = ci.observe(at_limit())
        assert late.outcome == RUNNING and late.detail["running"] == ["test"]
        # Before the limit it is the same wait as ever: no answer.
        assert ci(call("checking")) is None
        assert kept == []
        # Completed: green, and what it took is kept for the repository.
        w.fake.check(w.repo, pull.head, "test", took=1800)
        green = ci.observe(at_limit())
        assert green.outcome == "green"
    assert kept and kept[-1][0] == REPO
    assert [(run.name, run.seconds) for run in kept[-1][1]] == [("test", 1800.0)]


@requires_postgres
def test_the_ci_adapter_keeps_what_runs_took_in_the_database() -> None:
    from tests.kernel_db import database

    for connect in database():
        with world() as w:
            items = Items(connect)
            ci = CiAdapter(w.port, w.target_of, durations=items.record_durations)
            w.fake.protect(w.repo, "main", ["test"])
            pull = w.open()
            w.fake.check(w.repo, pull.head, "test", took=1795)
            assert ci(call("checking"))["outcome"] == "green"  # type: ignore[index]
            assert ci(call("checking"))["outcome"] == "green"  # type: ignore[index]
        with connect() as conn:
            rows = conn.execute(
                "SELECT base, seconds, finished_at FROM sortyard.check_run_duration"
            ).fetchall()
            # Kept by when GitHub says it finished, not when it was seen.
            assert [(base, seconds) for base, seconds, _ in rows] == [("main", 1795.0)]
            assert rows[0][2] < datetime.now(UTC) - timedelta(days=30)


# --- the workflow ------------------------------------------------------------------------------

RUN: dict[str, Any] = {"outcome": RUNNING, "detail": {"running": ["test"]}}


def test_a_head_with_a_run_in_progress_is_waited_for_up_to_the_ceiling() -> None:
    """A run in progress at 10 minutes is not sent to the default: the stay goes on, and a green
    after two hours moves the item on with no limit passed and no decision."""
    fakes = Fakes(script={"checking": [SILENT, *[RUN] * 40]})

    async def scenario() -> Any:
        async with kernel(fakes, SHIPPED) as k:
            identifier = await k.start(table=SHIPPED)
            one_timer(await k.idle_in(identifier, "checking"), TEN)
            for _ in range(12):  # two hours, a limit at a time
                await k.clock.advance(TEN)
                await asyncio.sleep(0.05)
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("checking")),
                lambda calls: len(calls) >= 12,
                "the limit asked again while the run is in progress",
            )
            await k.idle_in(identifier, "checking")
            await send_outcome(k.engine, identifier, state="checking", outcome="green")
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    assert not [e for e in fakes.events if e["cause"] == "limit"]
    assert not fakes.questions
    checking = fakes.calls_for("checking")
    assert {c["attempt"] for c in checking} == {1}  # one stay, never redispatched
    assert [c["cause"] for c in checking[1:]] == [LIMIT_STATUS] * (len(checking) - 1)
    assert fakes.states().count("checking") == 1


def test_a_run_still_in_progress_at_the_ceiling_gets_the_default() -> None:
    fakes = Fakes(script={"checking": [SILENT, *[RUN] * 40]})

    async def scenario() -> Any:
        async with kernel(fakes, SHIPPED) as k:
            identifier = await k.start(table=SHIPPED)
            await k.idle_in(identifier, "checking")
            for _ in range(18):
                await k.clock.advance(TEN)
                await asyncio.sleep(0.05)
            await until(
                lambda: asyncio.sleep(0, [e for e in fakes.events if e["cause"] == "limit"]),
                bool,
                "the default at the ceiling",
            )
            return [e for e in fakes.events if e["cause"] == "limit"]

    passed = asyncio.run(scenario())
    assert passed[0]["from_state"] == "checking" and passed[0]["action"] == "rerun-checks"
    asked = [c for c in fakes.calls_for("checking") if c["attempt"] == 1]
    assert len(asked) == 1 + 18  # the dispatch, then a look at each limit: 10m, 20m, .., 3h


def test_on_a_table_without_running_the_limit_is_final_as_before() -> None:
    """An item on a table without the key (one adopted before it, or a running workflow) is
    answered as before: the running answer is no outcome of the state, the default applies."""
    old = states.load(_verify_text())
    fakes = Fakes(script={"checking": [SILENT, RUN, SILENT, SILENT]})

    async def scenario() -> Any:
        async with kernel(fakes, old) as k:
            identifier = await k.start(table=old)
            one_timer(await k.idle_in(identifier, "checking"), TEN)
            await k.clock.advance(TEN)
            await until(
                lambda: asyncio.sleep(0, [e for e in fakes.events if e["cause"] == "limit"]),
                bool,
                "the default at 10 minutes",
            )
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("checking")),
                lambda calls: len(calls) >= 3,
                "the retry's dispatch",
            )

    asyncio.run(scenario())
    assert [c["cause"] for c in fakes.calls_for("checking")][:3] == [
        "outcome",
        LIMIT_STATUS,
        "limit",
    ]


def test_a_queued_run_is_not_running_and_a_stay_without_a_ceiling_is_never_told_running() -> None:
    with world() as w:
        ci = CiAdapter(w.port, w.target_of, lambda: False)
        w.fake.protect(w.repo, "main", ["test"])
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test", None, queued=True)
        assert ci.observe(at_limit()).outcome != RUNNING  # not started executing
        w.fake.check(w.repo, pull.head, "test", None)
        assert ci.observe(at_limit()).outcome == RUNNING
        # A table without the key (one adopted with an outcome of that name, say): as before.
        assert ci.observe(at_limit(running=False)).outcome != RUNNING


def test_a_red_head_keeps_what_every_wanted_check_took() -> None:
    kept: list[Check] = []
    with world() as w:
        ci = CiAdapter(w.port, w.target_of, durations=lambda r, base, head, runs: kept.extend(runs))
        w.fake.protect(w.repo, "main", ["test", "lint"])
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test", took=1800)
        w.fake.check(w.repo, pull.head, "lint", "failure", took=5)
        ci(call("checking"))
    assert sorted((run.name, run.seconds) for run in kept) == [("lint", 5.0), ("test", 1800.0)]


@requires_postgres
def test_history_is_the_bases_checks_by_when_they_finished() -> None:
    from tests.kernel_db import database

    now = datetime.now(UTC)
    for connect in database():
        items = Items(connect)
        old = now - timedelta(days=60)
        items.record_durations(REPO, "main", "h0", [took(3600, "gone", 1, old)])
        items.record_durations(REPO, "release", "r1", [took(7200, "test", 2, now)])
        items.record_durations(REPO, "main", "h1", [took(600, "test", 3, now)])
        items.record_durations(REPO, "main", "h1", [took(900, "old-check", 4, now)])
        for head, run_id in (("h2", 5), ("h3", 6), ("h4", 7)):
            items.record_durations(REPO, "main", head, [took(300, "test", run_id, now)])
        with connect() as conn:
            # A run that finished 60 days ago is not recent, whenever it was seen; the release
            # branch's check is not main's; one the last three heads did not run no longer counts.
            assert longest_check(conn, REPO, "main") == 600
            assert longest_check(conn, REPO, "release") == 7200
            assert longest_check(conn, REPO, "main", ["nothing"]) is None


HISTORY = states.with_history_limit(SHIPPED, 31 * 60)


def test_a_head_no_run_started_for_is_probed_at_the_start_window() -> None:
    """With a limit from history (47m), a head with no run is still probed at 10 minutes."""
    assert HISTORY.states["checking"].start == TEN
    assert states.from_record(states.to_record(HISTORY)).states["checking"].start == TEN
    no_run: dict[str, Any] = {"outcome": "output-unavailable", "detail": {"finding": "none"}}
    fakes = Fakes(script={"checking": [SILENT, no_run]})

    async def scenario() -> Any:
        async with kernel(fakes, HISTORY) as k:
            identifier = await k.start(table=HISTORY)
            await k.idle_in(identifier, "checking")
            await k.clock.advance(TEN)
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("checking")),
                lambda calls: len(calls) >= 2,
                "the probe at the start window",
            )
            await until(
                lambda: asyncio.sleep(0, fakes.states()),
                lambda moved: "decision" in moved,
                "output-unavailable at 10 minutes, as today",
            )

    asyncio.run(scenario())
    probe = fakes.calls_for("checking")[1]
    assert probe["cause"] == LIMIT_STATUS and probe["running"] is True


def test_a_run_in_progress_at_the_start_window_waits_for_the_limit_from_history() -> None:
    fakes = Fakes(script={"checking": [SILENT, RUN, SILENT]})

    async def scenario() -> Any:
        async with kernel(fakes, HISTORY) as k:
            identifier = await k.start(table=HISTORY)
            await k.idle_in(identifier, "checking")
            await k.clock.advance(TEN)
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("checking")),
                lambda calls: len(calls) >= 2,
                "the probe at the start window",
            )
            await k.clock.advance(timedelta(minutes=20))
            await asyncio.sleep(0.1)
            assert len(fakes.calls_for("checking")) == 2  # not yet: the limit is 47m
            await k.clock.advance(timedelta(minutes=17))
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("checking")),
                lambda calls: len(calls) >= 3,
                "the probe at the limit",
            )

    asyncio.run(scenario())
    first = fakes.calls_for("checking")[:3]  # one stay: the dispatch, at 10m, at 47m
    assert [(c["attempt"], c["cause"]) for c in first] == [
        (1, "outcome"),
        (1, LIMIT_STATUS),
        (1, LIMIT_STATUS),
    ]


# --- the running ceiling from history (sy-hung-ci-caught-in-an-hour) -------------------------


def ceilings(table: states.StateTable) -> dict[str, timedelta | None]:
    return {name: table.states[name].running for name in CI_STATES}


SIXTY_FOUR, THIRTY = timedelta(minutes=64), timedelta(minutes=30)


def test_the_running_ceiling_is_twice_the_longest_run_between_30m_and_3h() -> None:
    assert ceilings(states.with_history_limit(SHIPPED, 32 * 60)) == dict.fromkeys(
        CI_STATES, SIXTY_FOUR
    )
    assert ceilings(states.with_history_limit(SHIPPED, None)) == dict.fromkeys(CI_STATES, CEILING)
    assert ceilings(states.with_history_limit(SHIPPED, 90)) == dict.fromkeys(CI_STATES, THIRTY)
    assert ceilings(states.with_history_limit(SHIPPED, 0)) == dict.fromkeys(CI_STATES, THIRTY)
    assert ceilings(states.with_history_limit(SHIPPED, 5 * 3600)) == dict.fromkeys(
        CI_STATES, CEILING
    )
    # A quick check changes no limit, but the ceiling still comes down to 30m.
    quick = states.with_history_limit(SHIPPED, 90)
    assert limits(quick) == dict.fromkeys(CI_STATES, TEN)
    again = states.from_record(states.to_record(states.with_history_limit(SHIPPED, 32 * 60)))
    assert ceilings(again) == dict.fromkeys(CI_STATES, SIXTY_FOUR)


async def hung_to_decision(k: Kernel, began: datetime) -> list[float]:
    """Move the clock a minute at a time until the item reaches decision; the minutes (from
    `began`) at which each limit passed and its default applied."""
    fakes = k.fakes
    passed: list[float] = []
    for _ in range(8 * 60):
        if "decision" in fakes.states():
            return passed
        seen = len([e for e in fakes.events if e["cause"] == "limit"])
        await k.clock.advance(timedelta(minutes=1))
        await asyncio.sleep(0.03)
        if len([e for e in fakes.events if e["cause"] == "limit"]) > seen:
            now = await k.clock.now()
            passed.append((now - began).total_seconds() / 60)
            await until(
                lambda: asyncio.sleep(0, fakes.states()),
                lambda moved: moved[-1:] in (["checking"], ["decision"]),
                "the stay's default applied",
            )
    raise AssertionError(f"never reached decision: {fakes.states()}")


class Recording(Fakes):
    """The CI states owned by the real CI adapter (`ci`), reading a fake GitHub on which the
    head's required check stays in progress; every transition is also written by the kernel's
    own record step (the Event Ledger and the item row), and the decision service looks at the
    item over the API (GET /items/{id}) when it is asked."""

    def __init__(self, ledger: Ledger, api: Api, ci: CiAdapter) -> None:
        super().__init__()
        self.ledger, self.api, self.ci = ledger, api, ci
        self.seen_at_decision: list[Any] = []

    def owner(self, call: Any) -> Any:
        if call["state"] not in CI_STATES:
            return super().owner(call)
        self.calls.append(call)
        return self.ci(dict(call))

    def record(self, event: Any) -> None:
        self.ledger.record(event)
        super().record(event)

    def decide(self, question: Any) -> Any:
        self.seen_at_decision.append(self.api.ws("GET", "/items/ITEM-1", "viewer").body)
        return super().decide(question)


def timeline(api: Api, item: str) -> list[tuple[str, str, datetime]]:
    """The item's timeline as GET /items/{item}/timeline serves it, after its admission: each
    transition as (its cause, the state entered, when)."""
    reply = api.ws("GET", f"/items/{item}/timeline?limit=200", "viewer")
    assert reply.status == 200, reply.body
    return [
        (e["facts"]["cause"], e["transition"]["to"], datetime.fromisoformat(e["ts"]))
        for e in reply.body["items"]
        if e["transition"]["name"] != "admit"
    ]


@requires_postgres
@pytest.mark.parametrize(
    ("minutes", "ceiling", "retry"),
    [
        # The day's runs: twice 32 minutes; the re-run waits the limit from history (48m).
        ((24, 27, 32, 29), SIXTY_FOUR, timedelta(minutes=48)),
        ((), CEILING, TEN),  # no history: the 3h maximum
        ((1.5,), THIRTY, TEN),  # a quick check: never below 30m
        ((0,), THIRTY, TEN),  # a run kept at zero seconds is history too: the floor, not 3h
    ],
)
def test_admission_starts_the_workflow_that_cuts_a_hung_run_off_at_its_ceiling(
    minutes: tuple[float, ...], ceiling: timedelta, retry: timedelta
) -> None:
    """CASE 2-3, end to end: POST /items admits the item and, through the service's own start,
    starts its workflow in the engine (no table handed over by the test). Its check run never
    finishes. The first default lands at the ceiling from history, not before, one re-run is
    made, and after one limit more the item is in decision: as GET /items/{id} and its
    timeline (written by the kernel's record step) show."""

    async def scenario(w: Any) -> tuple[list[float], Recording, list[tuple[str, str, datetime]]]:
        async with time_skipping_engine() as skipping:
            blocking = BlockingEngine(skipping.target)

            def start(tenant: str, item: str, risk_tier: str, table: states.StateTable) -> None:
                blocking.call(
                    lambda e: start_item(e, item, tenant=tenant, risk_tier=risk_tier, table=table)
                )

            apis = running_api(kernel=handlers.Kernel({LANE.name: LANE}, start))
            api = next(apis)
            try:
                connect = functools.partial(psycopg.connect, api.conninfo, autocommit=True)
                items = Items(connect)
                for n, each in enumerate(minutes):
                    kept = took(each * 60, run_id=n + 1)
                    items.record_durations(REPO, "main", f"ITEM-1-h{n}", [kept])
                # The real CI adapter, on the fake GitHub: the item's pull request, whose
                # required check `test` started and never ends.
                w.fake.protect(w.repo, "main", ["test"])
                head = w.open("ITEM-1").head
                w.fake.check(w.repo, head, "test", None)
                ci = CiAdapter(w.port, lambda tenant, item: Target(REPO, "main"), lambda: False)
                fakes = Recording(Ledger(connect), api, ci)
                owners = {s.owner: fakes.owner for s in SHIPPED.states.values() if s.owner}
                registry = Registry()
                register(registry, owners=owners, decide=fakes.decide, record=fakes.record)
                worker = asyncio.create_task(skipping.engine.run_worker(registry))
                try:
                    began = await skipping.clock.now()
                    await asyncio.to_thread(admit_ok, api, "ITEM-1")
                    k = Kernel(skipping.engine, skipping.clock, fakes)
                    await k.idle_in(workflow_id(WS, "ITEM-1"), "checking")
                    passed = await hung_to_decision(k, began)
                    # The decision service is asked after the transition is recorded: the
                    # worker runs until it has looked.
                    await until(
                        lambda: asyncio.sleep(0, fakes.seen_at_decision),
                        bool,
                        "the decision service asked",
                    )
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                return passed, fakes, await asyncio.to_thread(timeline, api, "ITEM-1")
            finally:
                blocking.close()
                next(apis, None)

    with world() as w:
        passed, fakes, path = asyncio.run(scenario(w))

    # The item's own history up to its decision, as the API serves it: into checking, the
    # stay's default at the ceiling (the one re-run: checking again), at the limit after it
    # the default again, into decision. Nothing else came between.
    upto = path[: [to for _, to, _ in path].index("decision") + 1]
    assert [(cause, to) for cause, to, _ in upto[-3:]] == [
        ("outcome", "checking"),
        ("limit", "checking"),
        ("limit", "decision"),
    ], path
    entered, rerun, decided = (at for _, _, at in upto[-3:])
    # The re-run comes at the ceiling (the clock moves a minute at a time), not before and not
    # at 3h when history says less; the decision one checking limit after it.
    assert ceiling <= rerun - entered < ceiling + timedelta(minutes=2), path
    assert retry <= decided - rerun < retry + timedelta(minutes=2), path
    assert len(passed) == 2, passed
    # When the decision service is asked, the item is in decision (GET /items/{id}).
    assert [seen["state"] for seen in fakes.seen_at_decision][:1] == ["decision"]
    # Each look at a limit asked the provider whether the run was still going (`running`), and
    # the CI adapter answered so until the ceiling.
    looks = [c for c in fakes.calls_for("checking") if c["cause"] == LIMIT_STATUS]
    assert looks and all(c.get("running") for c in looks), looks
    # One re-run: the run dispatched twice, at attempts 1 and 2.
    assert {c["attempt"] for c in fakes.calls_for("checking") if c["cause"] != "decision"} == {
        1,
        2,
    }


# --- sharded jobs (sy-ci-adapter-sharded-jobs) -------------------------------------------------
# The PR's CI runs `pytest (k/n)` shards and a gating `test` job that needs them, so `test`
# starts last: while the shards run, `test` has no run at all.

SHARDS = ("pytest (1/2)", "pytest (2/2)")
MAIN_CI, PR_CI, OTHER_CI = 77_001, 77_002, 77_003


def sharded(w: Any, *, done: bool, other: bool = False) -> str:
    """Main's CI run (green), and the pull request's: `checks`, `select tests` and the shards,
    the last one still in progress unless `done`; its gate `test` has not started. `other`:
    another workflow's job in progress on the head. Every check is an Actions job, and the
    workflow each ran is read (Actions read). Returned: the head."""
    w.fake.granted["walwarden"]["actions"] = "read"
    w.fake.protect(w.repo, "main", ["test"])
    base = w.repo.refs["refs/heads/main"]
    for name in ("checks", "select tests", "full suite", "test"):
        w.fake.check(w.repo, base, name, log=b"ok\n", workflow_run=MAIN_CI)
    head = w.open().head
    for name in ("checks", "select tests", SHARDS[0]):
        w.fake.check(w.repo, head, name, log=b"ok\n", workflow_run=PR_CI)
    shard = "success" if done else None
    w.fake.check(w.repo, head, SHARDS[1], shard, log=b"", workflow_run=PR_CI)
    if other:
        w.fake.workflow_names[OTHER_CI] = "Docs"
        w.fake.check(w.repo, head, "docs preview", None, log=b"", workflow_run=OTHER_CI)
    return str(head)


def limits_passed(fakes: Fakes) -> list[Any]:
    return [e for e in fakes.events if e["cause"] == "limit"]


def on_ci(w: Any) -> Any:
    from tests.test_red_carries_failure import OnGitHub

    return OnGitHub(ci=CiAdapter(w.port, w.target_of, lambda: False))


def test_case_3_running_shards_extend_the_stay_and_finished_ones_with_no_gate_end_it() -> None:
    """The item's checking stay at its 10-minute limit while a shard runs and `test` has not
    started: the stay goes on, a limit at a time; once the shards end with `test` still absent,
    the next limit does what it does (its default: checks re-run)."""
    with world() as w:
        head = sharded(w, done=False)
        fakes = on_ci(w)

        async def scenario() -> None:
            async with kernel(fakes, SHIPPED) as k:
                identifier = await k.start(table=SHIPPED)
                await k.idle_in(identifier, "checking")
                for _ in range(3):  # 30 minutes, a limit at a time
                    await k.clock.advance(TEN)
                    await asyncio.sleep(0.05)
                await until(
                    lambda: asyncio.sleep(0, fakes.calls_for("checking")),
                    lambda calls: len(calls) >= 4,
                    "the limit asked again while the shard runs",
                )
                assert not limits_passed(fakes)  # extended: no default yet
                w.fake.check(w.repo, head, SHARDS[1], "success", workflow_run=PR_CI)
                await k.clock.advance(TEN)
                await until(lambda: asyncio.sleep(0, limits_passed(fakes)), bool, "the default")

        asyncio.run(scenario())
        asked = [c for c in fakes.calls_for("checking") if c["attempt"] == 1]
        assert [c["cause"] for c in asked] == ["outcome", *[LIMIT_STATUS] * 4]
        (passed, *_) = limits_passed(fakes)
        assert passed["from_state"] == "checking" and passed["action"] == "rerun-checks"


def test_case_3_shards_running_to_the_ceiling_get_the_default_there() -> None:
    with world() as w:
        sharded(w, done=False)
        fakes = on_ci(w)

        async def scenario() -> None:
            async with kernel(fakes, SHIPPED) as k:
                identifier = await k.start(table=SHIPPED)
                await k.idle_in(identifier, "checking")
                for _ in range(18):
                    await k.clock.advance(TEN)
                    await asyncio.sleep(0.05)
                await until(
                    lambda: asyncio.sleep(0, limits_passed(fakes)), bool, "the default at 3h"
                )

        asyncio.run(scenario())
        (passed, *_) = limits_passed(fakes)
        assert passed["from_state"] == "checking" and passed["action"] == "rerun-checks"
        asked = [c for c in fakes.calls_for("checking") if c["attempt"] == 1]
        assert len(asked) == 1 + 18  # the dispatch, then a look at each limit: 10m, .., 3h


@pytest.mark.parametrize("other", [False, True], ids=["alone", "another-workflow-running"])
def test_case_4_no_job_of_the_ci_run_in_progress_and_no_test_the_limit_does_what_it_does(
    other: bool,
) -> None:
    """Shards done, `test` absent: the 10-minute limit takes its default, even while another
    workflow's job runs on the head (it is not the head's CI run)."""
    with world() as w:
        sharded(w, done=True, other=other)
        fakes = on_ci(w)

        async def scenario() -> None:
            async with kernel(fakes, SHIPPED) as k:
                identifier = await k.start(table=SHIPPED)
                await k.idle_in(identifier, "checking")
                await k.clock.advance(TEN)
                await until(
                    lambda: asyncio.sleep(0, limits_passed(fakes)), bool, "the default at 10m"
                )

        asyncio.run(scenario())
        (passed, *_) = limits_passed(fakes)
        assert passed["from_state"] == "checking" and passed["action"] == "rerun-checks"
        asked = [c for c in fakes.calls_for("checking") if c["attempt"] == 1]
        assert [c["cause"] for c in asked] == ["outcome", LIMIT_STATUS]


@pytest.mark.parametrize("how", ["named-otherwise", "named-the-same", "base-gate-unread"])
def test_case_4_another_workflow_sharing_a_ci_job_name_is_not_the_head_s_ci_run(how: str) -> None:
    """Shards done, `test` absent, and another workflow on the head has a `checks` job too (as
    main's CI run does) beside its `docs preview` job in progress: the head's CI run is told by
    its workflow's identity (its id), not by a job name nor by the name GitHub shows it by
    (`named-the-same`: shown as `CI`, as main's CI is), so the 10-minute limit takes its
    default. When what workflow main's gate ran is not read (`base-gate-unread`: GitHub answers
    404 for its job), no job of the head is matched to it by name instead."""
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "read"  # the workflow a job ran is read
        w.fake.workflow_names[OTHER_CI] = "CI" if how == "named-the-same" else "Docs"
        w.fake.workflow_ids[OTHER_CI] = 4242
        w.fake.protect(w.repo, "main", ["test"])
        base = w.repo.refs["refs/heads/main"]
        for name in ("checks", "select tests", "full suite", "test"):
            gate_unread = name == "test" and how == "base-gate-unread"
            log = None if gate_unread else b"ok\n"  # no Actions job: its read is a 404
            w.fake.check(w.repo, base, name, log=log, workflow_run=MAIN_CI)
        head = w.open().head
        for name in ("checks", "select tests", *SHARDS):
            w.fake.check(w.repo, head, name, log=b"ok\n", workflow_run=PR_CI)
        w.fake.check(w.repo, head, "checks", log=b"ok\n", again=True, workflow_run=OTHER_CI)
        w.fake.check(w.repo, head, "docs preview", None, log=b"", workflow_run=OTHER_CI)
        fakes = on_ci(w)

        async def scenario() -> None:
            async with kernel(fakes, SHIPPED) as k:
                identifier = await k.start(table=SHIPPED)
                await k.idle_in(identifier, "checking")
                await k.clock.advance(TEN)
                await until(
                    lambda: asyncio.sleep(0, limits_passed(fakes)), bool, "the default at 10m"
                )

        asyncio.run(scenario())
        (passed, *_) = limits_passed(fakes)
        assert passed["from_state"] == "checking" and passed["action"] == "rerun-checks"
        asked = [c for c in fakes.calls_for("checking") if c["attempt"] == 1]
        assert [c["cause"] for c in asked] == ["outcome", LIMIT_STATUS]
