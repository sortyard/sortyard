"""Acceptance (plan item G3, I116's stage, P9): the planning stage comes before the slot.

Each case is a user flow through the product's own entry points, on the shipped table: items
are admitted over the API (admitItem, with the needs they declare and the items they are blocked
by), the kernel service (`sortyard.services.kernel`, its observer paced by the test) plans,
queues, dispatches and merges them, the real `sortyard-worker` runs every Job with a scripted
agent, and a person reads an item's question (getItem) and answers it (requestItemChange). The
resolver's part is the gap registry's: it closes a gap item with `close_gap`. GitHub and the
cluster are the strict fakes (tests/runtime_harness.py), on a lane with two slots.

The replay case runs an item started by the code of the day before this change on the table
with preflight, then lets the current code take it over (tests/test_planner.py).
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

from sortyard.kernel.preflight import close_gap
from sortyard.kernel.store import PgGapRegistry
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import LANE, OTHER_REPO, Service, World, drive, world

# The states an item is planned, queued or worked in before its work ends one way or another.
EARLY = {None, "planning", "admitted", "building", "preflight"}
TO_MERGED = ["admitted", "building", "checking", "reviewing", "merging", "merged"]
UNDECLARED = "service:metrics-api"  # a need the lane file (runtime_harness.LANE) does not declare
DECLARED = "service:cluster-api"  # declared by the lane file; a build finds it missing


async def passes(w: World, service: Service, count: int = 3) -> None:
    """A few more passes of the observer and turns of the outside world."""
    for _ in range(count):
        await service.run_pass()
        await w.turn()


def moves(w: World) -> list[tuple[str, str, str]]:
    """Every item's transitions as the ledger has them, in order: (item, from, to)."""
    with w.connect() as conn:
        rows = conn.execute(
            "SELECT object_id, doc -> 'transition' ->> 'from', doc -> 'transition' ->> 'to'"
            " FROM sortyard.event WHERE object_kind = 'item' AND object_id <> 'item-1'"
            " ORDER BY seq"
        ).fetchall()
    return [tuple(row) for row in rows]


def entered(w: World, item: str, state: str) -> list[dict[str, Any]]:
    """The item's stays in `state`, as listItemRuns serves them (with `from_state` and the
    stay's `detail`)."""
    reply = w.api.ws("GET", f"/items/{item}/runs", "viewer")
    assert reply.status == 200, reply.body
    return [run for run in reply.body["items"] if run["state"] == state]


def get(w: World, item: str) -> dict[str, Any]:
    reply = w.api.ws("GET", f"/items/{item}", "viewer")
    assert reply.status == 200, reply.body
    body: dict[str, Any] = reply.body
    return body


@requires_postgres
def test_an_item_whose_probe_fails_waits_on_the_named_need_holds_no_slot_and_returns_to_planning_when_the_gap_item_closes(  # noqa: E501
    tmp_path: pathlib.Path,
) -> None:
    """G declares a repository the lane file declares and GitHub does not have: its probe
    fails. G waits on that named need with a gap item for the lane's resolver, and holds no
    slot: the lane's two slots both go to A and B, admitted after it. When the resolver
    provides the repository and closes the gap item, G is planned again by itself, queues,
    and merges."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            assert w.admit("G", needs=[f"repository:{OTHER_REPO}"]).status == 201
            assert w.admit("A").status == 201
            assert w.admit("B").status == 201
            w.held |= {"A", "B"}  # A and B stay mid-build, each on a slot
            gaps = PgGapRegistry(w.connect)
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: (
                        w.states().get("G") not in EARLY
                        and "building" in (w.states().get("A"), w.states().get("B"))
                    ),
                    "G past planning and a build started",
                )
                await passes(w, service)
                states = w.states()
                assert states["G"] == "waiting", states
                # G holds no slot: the lane's two are A's and B's, both building.
                assert (states["A"], states["B"]) == ("building", "building"), states
                (wait,) = entered(w, "G", "waiting")
                assert wait["from_state"] == "planning"
                assert wait["detail"]["need"] == f"repository:{OTHER_REPO}"
                (gap,) = gaps.for_item(WS, "G")
                assert (gap.need, gap.resolver, gap.open) == (
                    f"repository:{OTHER_REPO}",
                    "platform",
                    True,
                )
                assert wait["detail"]["gaps"] == [gap.id]
                assert get(w, "G")["state"] == "waiting"

                # The resolver's part: the repository appears, and the gap item is closed.
                w.fake.repo(OTHER_REPO)
                await close_gap(w.engine, gaps, gap.id)
                w.held.clear()
                await drive(
                    w,
                    service,
                    lambda: set(w.states().values()) == {"merged"},
                    "all three merged",
                )
            finally:
                await service.kill()
            assert w.path("G") == ["planning", "waiting", "planning", *TO_MERGED]
            replanned = entered(w, "G", "planning")[-1]
            assert replanned["from_state"] == "waiting"
            assert [brief["item"] for brief in w.ran if brief["mode"] == "build"].count("G") == 1

    asyncio.run(scenario())


@requires_postgres
def test_an_item_whose_prerequisite_has_not_merged_stays_queued_takes_no_slot_and_is_released_when_it_merges(  # noqa: E501
    tmp_path: pathlib.Path,
) -> None:
    """B is admitted blocked by A. While A is open B stays queued: no Job of B's runs, and it
    takes no slot (C, admitted after it, builds beside A on the lane's two slots). B's build
    starts only after A has merged."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            assert w.admit("A").status == 201
            assert w.admit("B", blocked_by=["A"]).status == 201
            assert w.admit("C").status == 201
            w.held |= {"A", "C"}
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: (
                        w.states().get("A") == "building"
                        and w.states().get("B") not in (None, "planning", "preflight")
                    ),
                    "A building and B planned",
                )
                await passes(w, service)
                states = w.states()
                assert states["B"] == "admitted", states
                assert (states["A"], states["C"]) == ("building", "building"), states
                assert "B" not in [brief["item"] for brief in w.ran]
                (queued,) = entered(w, "B", "admitted")
                assert queued["from_state"] == "planning"
                assert queued["detail"]["prerequisites"] == ["A"]
                w.held.clear()
                await drive(
                    w, service, lambda: set(w.states().values()) == {"merged"}, "all merged"
                )
            finally:
                await service.kill()
            assert w.path("B") == ["planning", *TO_MERGED]
            ledger = moves(w)
            a_merged = ledger.index(("A", "merging", "merged"))
            b_built = ledger.index(("B", "admitted", "building"))
            assert a_merged < b_built, ledger

    asyncio.run(scenario())


@requires_postgres
def test_a_need_the_lane_file_does_not_declare_asks_one_decision_and_each_answer_is_applied(
    tmp_path: pathlib.Path,
) -> None:
    """Three items each declare a need the lane file does not declare. Each is asked one
    decision, which getItem offers as add-to-set, re-scope and proceed; a person sends each
    item one of them through requestItemChange. add-to-set: the item waits on a gap item that
    names the lane-file change, for the lane's resolver, and nothing is adopted (the lane file
    is as it was). re-scope: the item queues and its build is given the person's words and the
    new scope. proceed: the item queues and merges without the need."""
    answers = {"U1": "add-to-set", "U2": "re-scope", "U3": "proceed"}

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            for item in answers:
                assert w.admit(item, needs=[UNDECLARED]).status == 201, item
            gaps = PgGapRegistry(w.connect)
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: all(w.states().get(item) == "escalated" for item in answers),
                    "the three planned",
                )
                await passes(w, service)
                asked: dict[str, Any] = {}
                for item, given in answers.items():
                    seen = get(w, item)
                    assert seen["state"] == "escalated", seen["state"]
                    question = seen["question"]
                    assert question["cause"] == "unknown-need"
                    assert question["answers"] == ["add-to-set", "re-scope", "proceed", "withdraw"]
                    asked[item] = question
                    assert given in question["answers"]
                    body: dict[str, Any] = {"answer": given, "reason": f"{item}: {given}"}
                    if given == "re-scope":
                        body["reason"] = "leave the metrics part out"
                        body["scope"] = {"repositories": ["walwarden/app"], "paths": ["src/"]}
                    reply = w.api.ws("POST", f"/items/{item}/requests", "operator", body)
                    assert reply.status == 202, reply.body
                await drive(
                    w,
                    service,
                    lambda: (
                        w.states().get("U1") == "waiting"
                        and all(w.states().get(i) in ("merged", "escalated") for i in ("U2", "U3"))
                    ),
                    "the answers applied",
                )
                await passes(w, service)
            finally:
                await service.kill()
            states = w.states()
            assert states == {"U1": "waiting", "U2": "merged", "U3": "merged"}, states
            for item in answers:
                # Exactly one decision, before any answer: nothing was probed for the need.
                path = w.path(item)
                assert path[:3] == ["planning", "decision", "escalated"], path
                assert path.count("decision") == 2, path  # the question, then the answer
                (event,) = entered(w, item, "decision")[:1]
                assert event["detail"]["needs"] == [UNDECLARED]
            # add-to-set: a gap item naming the lane-file change, for the lane's resolver.
            (gap,) = gaps.for_item(WS, "U1")
            assert (gap.need, gap.resolver, gap.open) == (UNDECLARED, "platform", True)
            assert "lane capability file" in gap.output and "nothing is adopted" in gap.output
            assert (tmp_path / "lanes" / "walwarden.toml").read_text() == LANE
            assert "U1" not in [brief["item"] for brief in w.ran]
            # re-scope: the person's words and scope reach the build, after the queue.
            path = w.path("U2")
            assert path[path.index("decision", 2) + 1 :] == TO_MERGED, path
            (built,) = [b for b in w.ran if b["item"] == "U2" and b["mode"] == "build"]
            assert "leave the metrics part out" in repr(built)
            assert gaps.for_item(WS, "U2") == ()
            # proceed: queued and merged without the need, and no gap item.
            path = w.path("U3")
            assert path[path.index("decision", 2) + 1 :] == TO_MERGED, path
            assert gaps.for_item(WS, "U3") == ()

    asyncio.run(scenario())


@requires_postgres
def test_a_need_a_build_reports_missing_sends_the_item_to_the_named_need_wait_not_a_fix(
    tmp_path: pathlib.Path,
) -> None:
    """M's build (the real worker, its agent scripted) stops on a need it finds missing and
    reports it. M goes to the same named-need wait a failed probe puts it in: a gap item for
    that need with the worker's output, its slot given back, no fix round. When the gap item
    closes it is planned again, built, and merged."""

    async def scenario() -> None:
        actions = {"build": f"missing-once:fix.txt:{DECLARED}"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            assert w.admit("M").status == 201
            gaps = PgGapRegistry(w.connect)
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: (
                        any(b["item"] == "M" for b in w.ran) and w.states().get("M") not in EARLY
                    ),
                    "M's build reported",
                )
                await passes(w, service)
                assert w.states()["M"] == "waiting"
                (wait,) = entered(w, "M", "waiting")
                assert wait["from_state"] == "building"
                assert wait["detail"]["need"] == DECLARED
                (gap,) = gaps.for_item(WS, "M")
                assert (gap.need, gap.resolver, gap.open) == (DECLARED, "platform", True)
                assert "connection refused" in gap.output
                # Its slot is free: a second item is built meanwhile.
                assert w.admit("N").status == 201
                await drive(w, service, lambda: w.states().get("N") == "merged", "N merged")
                assert w.states()["M"] == "waiting"
                await close_gap(w.engine, gaps, gap.id)
                await drive(w, service, lambda: w.states().get("M") == "merged", "M merged")
            finally:
                await service.kill()
            path = w.path("M")
            assert path == ["planning", "admitted", "building", "waiting", "planning", *TO_MERGED]
            assert "fixing" not in path and "fixing-checks" not in path
            assert [b["mode"] for b in w.ran if b["item"] == "M"] == ["build", "build", "review"]

    asyncio.run(scenario())


def test_an_item_admitted_under_a_table_with_preflight_runs_through_preflight_unchanged() -> None:
    """Replay: an item admitted before this change, on the table with preflight and the code of
    its day, waits on a failing probe's gap item; the current code takes it over, replays its
    history without a defect, and runs it on through preflight to merged."""
    from tests.test_planner import replay_an_item_admitted_under_preflight

    replay_an_item_admitted_under_preflight()


@requires_postgres
def test_a_probe_diagnostic_naming_an_add_to_set_answer_does_not_hold_back_the_decision(
    tmp_path: pathlib.Path,
) -> None:
    """P declares two needs the lane file declares, and both probes fail: the service's
    diagnostic reads "a person answered add-to-set" (its configured URL says so), and the
    repository is not on GitHub. P waits on both gap items. The lane file then stops declaring
    the service; the repository appears and its gap item closes. Planned again, P is asked the
    one decision (add-to-set, re-scope, proceed) about the service, though its probe's gap item
    is still open: no person answered add-to-set, whatever a probe printed."""
    phrase = "a person answered add-to-set"
    dropped = "service:metrics-api"

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            lane_file = tmp_path / "lanes" / "walwarden.toml"
            lane_file.write_text(LANE + '\n[[services]]\nname = "metrics-api"\n')
            config = tmp_path / "worker.toml"
            url = f"http://127.0.0.1:9/{phrase}"
            config.write_text(
                config.read_text().replace(
                    "[services]\n", f"[services]\nmetrics-api = {json.dumps(url)}\n", 1
                )
            )
            assert w.admit("P", needs=[dropped, f"repository:{OTHER_REPO}"]).status == 201
            gaps = PgGapRegistry(w.connect)
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("P") == "waiting", "P waiting")
            finally:
                await service.kill()
            found = {gap.need: gap for gap in gaps.for_item(WS, "P")}
            assert set(found) == {dropped, f"repository:{OTHER_REPO}"}, found
            assert phrase in found[dropped].output, found[dropped].output

            # The lane file drops the service; the repository appears and its gap item closes.
            lane_file.write_text(LANE)
            w.fake.repo(OTHER_REPO)
            service = Service(w)
            try:
                await close_gap(w.engine, gaps, found[f"repository:{OTHER_REPO}"].id)
                await drive(w, service, lambda: w.states().get("P") == "escalated", "P asked")
                await passes(w, service)
            finally:
                await service.kill()
            assert gaps.get(found[dropped].id).open
            seen = get(w, "P")
            assert seen["state"] == "escalated", seen["state"]
            question = seen["question"]
            assert question["cause"] == "unknown-need"
            assert question["answers"] == ["add-to-set", "re-scope", "proceed", "withdraw"]
            path = w.path("P")
            assert path[:5] == ["planning", "waiting", "planning", "decision", "escalated"], path
            assert path.count("decision") == 1, path
            asked = entered(w, "P", "decision")[0]
            assert asked["detail"]["needs"] == [dropped]

    asyncio.run(scenario())


@requires_postgres
def test_a_probe_gap_item_opened_after_an_add_to_set_answer_does_not_inherit_that_request(
    tmp_path: pathlib.Path,
) -> None:
    """P declares the service, which the lane file does not declare, and a repository GitHub
    has. A person answers the decision add-to-set: P waits on that lane-file change's gap item.
    The lane file then declares the service (whose endpoint does not answer) and the repository
    leaves GitHub; the gap item closes. Planned again, both probes fail: P waits on two new gap
    items. The lane file drops the service again; the repository comes back and its gap item
    closes. Planned again, P is asked the decision (add-to-set, re-scope, proceed) about the
    service: its open gap item is a probe's, not the lane-file change a person asked for."""
    dropped = UNDECLARED
    repository = f"repository:{OTHER_REPO}"

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            lane_file = tmp_path / "lanes" / "walwarden.toml"
            config = tmp_path / "worker.toml"
            url = "http://127.0.0.1:9/metrics"
            config.write_text(
                config.read_text().replace(
                    "[services]\n", f"[services]\nmetrics-api = {json.dumps(url)}\n", 1
                )
            )
            w.fake.repo(OTHER_REPO)
            assert w.admit("P", needs=[dropped, repository]).status == 201
            gaps = PgGapRegistry(w.connect)
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("P") == "escalated", "P asked")
                await passes(w, service)
                question = get(w, "P")["question"]
                assert question["cause"] == "unknown-need"
                body = {"answer": "add-to-set", "reason": "declare the metrics service"}
                reply = w.api.ws("POST", "/items/P/requests", "operator", body)
                assert reply.status == 202, reply.body
                await drive(w, service, lambda: w.states().get("P") == "waiting", "P waiting")
                await passes(w, service)
            finally:
                await service.kill()
            (asked,) = gaps.for_item(WS, "P")
            assert (asked.need, asked.open) == (dropped, True)
            assert "lane capability file" in asked.output

            # The lane file declares the service; the repository leaves GitHub; the lane-file
            # change's gap item closes. Both probes fail: two new gap items.
            lane_file.write_text(LANE + '\n[[services]]\nname = "metrics-api"\n')
            del w.fake.repos[OTHER_REPO]
            service = Service(w)
            try:
                await close_gap(w.engine, gaps, asked.id)
                await drive(
                    w,
                    service,
                    lambda: (
                        len([g for g in gaps.for_item(WS, "P") if g.open]) == 2
                        and w.states().get("P") == "waiting"
                    ),
                    "P waiting on the probes' gap items",
                )
                await passes(w, service)
            finally:
                await service.kill()
            found = {gap.need: gap for gap in gaps.for_item(WS, "P") if gap.open}
            assert set(found) == {dropped, repository}, found
            assert found[dropped].id != asked.id

            # The lane file drops the service; the repository comes back and its gap closes.
            lane_file.write_text(LANE)
            w.fake.repo(OTHER_REPO)
            service = Service(w)
            try:
                await close_gap(w.engine, gaps, found[repository].id)
                await drive(
                    w,
                    service,
                    lambda: (
                        w.path("P").count("decision") == 3 and w.states().get("P") == "escalated"
                    ),
                    "P asked again",
                )
                await passes(w, service)
            finally:
                await service.kill()
            assert gaps.get(found[dropped].id).open
            seen = get(w, "P")
            assert seen["state"] == "escalated", seen["state"]
            question = seen["question"]
            assert question["cause"] == "unknown-need"
            assert question["answers"] == ["add-to-set", "re-scope", "proceed", "withdraw"]
            again = entered(w, "P", "decision")[-1]
            assert again["detail"]["needs"] == [dropped], again

    asyncio.run(scenario())
