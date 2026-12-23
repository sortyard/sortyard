"""Acceptance (SY-V3-LANE-RUNTIME): admission checks an item, creates it and starts its workflow,
or refuses it and creates nothing.

The API service, the database, the admission check and the engine (its development server) are
real: a request goes over HTTP, and an admitted item's workflow is started in the engine through
the same blocking connection the service uses in a deployment. The lane is a capability file
loaded by the real loader.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import threading
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import psycopg.conninfo
from psycopg.types.json import Jsonb

from sortyard.api import handlers
from sortyard.api.permissions import OPERATIONS
from sortyard.engine import Engine, Registry, WorkflowNotFound
from sortyard.engine.blocking import BlockingEngine
from sortyard.engine.testing import local_engine
from sortyard.kernel import admission
from sortyard.kernel.admission import ref_safe
from sortyard.kernel.capabilities import CapabilityError, Lane, load
from sortyard.kernel.item import register, start_item, workflow_id
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import StateTable, shipped
from sortyard.kernel.store import Items
from sortyard.services import api as api_service
from tests.api_harness import ITEM, OTHER_WS, WS, Api, FakeStarts, project, running_api
from tests.kernel_harness import SILENT, Owners, until
from tests.pg import requires_postgres
from tests.runtime_harness import LANE as LANE_TEXT
from tests.runtime_harness import Service, drive, world
from tests.verify_table import verify_table
from tests.worker_harness import LANE

SPEC = {
    "runner": "local-agent",
    "outcome": "the widget counts to ten",
    "acceptance": [{"test": "tests/test_widget.py", "name": "the widget counts to ten"}],
    "notes": "anything else in a spec is kept as written",
}


def body(item: str = "ITEM-1", **over: Any) -> dict[str, Any]:
    return {
        "id": item,
        "project_id": "proj-a",
        "title": "Count to ten",
        "lane": "walwarden",
        "repository": "walwarden/app",
        "spec": SPEC,
        **over,
    }


@asynccontextmanager
async def admitting(lanes: list[Lane] | None = None) -> AsyncIterator[tuple[Api, Engine]]:
    """The API service on a fresh database, admitting against the walwarden lane (or the lanes
    given) and starting workflows in a real engine."""
    async with local_engine() as local:
        blocking = BlockingEngine(local.target)

        def start(tenant: str, item: str, risk_tier: str, table: StateTable) -> None:
            blocking.call(
                lambda e: start_item(e, item, tenant=tenant, risk_tier=risk_tier, table=table)
            )

        apis = running_api(
            signal_item=blocking.signal,
            kernel=handlers.Kernel({lane.name: lane for lane in lanes or [LANE]}, start),
        )
        try:
            yield next(apis), local.engine
        finally:
            blocking.close()
            next(apis, None)


def rows(api: Api) -> dict[str, int]:
    """How many rows admission could have written."""
    counted = {}
    with psycopg.connect(api.conninfo) as conn:
        for table in ("item", "item_spec", "item_link", "item_slot"):
            found = conn.execute(f"SELECT count(*) FROM sortyard.{table}").fetchone()
            assert found is not None
            counted[table] = found[0]
    return counted


def rules(reply: Any) -> list[str]:
    """The rule each reason of a refusal names."""
    assert reply.status == 422 and reply.body["reason_code"] == "admission", reply.body
    return sorted(reason.split(":")[0] for reason in reply.body["reasons"])


async def unknown(engine: Engine, item: str) -> bool:
    try:
        await engine.recorded(workflow_id(WS, item))
    except WorkflowNotFound:
        return True
    return False


@requires_postgres
def test_admit_item_refuses_what_fails_the_check_and_creates_nothing() -> None:
    """admitItem refuses a spec with a malformed need, a repository its lane does not declare,
    no acceptance test or an unresolved link, and creates nothing. (A well-formed need the lane
    file does not declare is the shipped table's planning stage's question, G3.)"""
    refused: dict[str, dict[str, Any]] = {
        "malformed-need": {"needs": ["secret:"]},
        "no-acceptance-test": {"spec": {**SPEC, "acceptance": []}},
        "unresolved-link": {"blocked_by": ["NO-SUCH-ITEM"]},
    }
    more: list[tuple[str, dict[str, Any]]] = [
        ("no-acceptance-test", {"spec": {"runner": "local-agent", "outcome": "it works"}}),
        # An acceptance entry with a name and no test file names no test.
        ("no-acceptance-test", {"spec": {**SPEC, "acceptance": [{"name": "it works"}]}}),
        ("undeclared-need", {"repository": "walwarden/elsewhere"}),
        ("malformed-need", {"needs": ["a-need-of-no-kind"]}),
        ("unknown-lane", {"lane": "no-such-lane"}),
        ("unknown-risk-tier", {"risk_tier": "extreme"}),
        ("unresolved-link", {"blocked_by": ["THEIRS"]}),  # an item of another tenant
        ("unresolved-link", {"blocked_by": ["ITEM-1"]}),  # itself
        ("unknown-project", {"project_id": "proj-nowhere"}),
        ("unknown-project", {"project_id": "proj-theirs"}),  # another tenant's project
        ("unknown-milestone", {"milestone_id": "ms-nowhere"}),
        # Ids the API's own pattern allows and git does not, as part of sortyard/<id>.
        ("unsafe-id", {"id": "ITEM:1"}),
        ("unsafe-id", {"id": "ITEM..1"}),
        ("unsafe-id", {"id": "ITEM-1.lock"}),
        ("unsafe-id", {"id": "ITEM-1/"}),
        ("unsafe-id", {"id": "group/.hidden"}),
    ]

    async def scenario() -> None:
        async with admitting() as (api, engine):
            Ledger(functools.partial(psycopg.connect, api.conninfo)).create_item(
                tenant=OTHER_WS, item="THEIRS", project="proj-a", title="Another tenant's"
            )
            theirs = {**project("proj-theirs"), "workspace_id": OTHER_WS}
            api.insert("project", theirs)
            before = rows(api)
            for rule, change in [*refused.items(), *more]:
                assert rules(api.ws("POST", "/items", "operator", body(**change))) == [rule], rule
            # Everything wrong at once: every reason is given, not the first.
            everything = body(
                needs=["secret:", "service:not-declared"],
                repository="walwarden/elsewhere",
                blocked_by=["NO-SUCH-ITEM", ITEM],
                spec={"notes": "no outcome, no acceptance"},
                risk_tier="extreme",
                project_id="proj-nowhere",
                milestone_id="ms-nowhere",
                id="ITEM:1",
            )
            assert rules(api.ws("POST", "/items", "admin", everything)) == [
                "malformed-need",
                "no-acceptance-test",
                "undeclared-need",
                "unknown-milestone",
                "unknown-project",
                "unknown-risk-tier",
                "unresolved-link",
                "unsafe-id",
            ]
            # A body that is not an admission at all is refused before the check.
            for malformed in (
                {**body(), "needs": "secret:MODEL_API_KEY"},
                {**body(), "spec": "do the thing"},
                {**body(), "surprise": 1},
                {key: value for key, value in body().items() if key != "lane"},
                body("not an id"),
            ):
                reply = api.ws("POST", "/items", "operator", malformed)
                assert reply.status == 422 and "reasons" not in reply.body, reply.body
            # Nothing was created: no row, and no workflow in the engine.
            assert rows(api) == before
            assert await unknown(engine, "ITEM-1")

    asyncio.run(scenario())


@requires_postgres
def test_an_item_of_a_project_the_lane_does_not_name_is_refused() -> None:
    """an item of a project the lane does not name is refused

    The walwarden lane names its project, so an item of the canary project is refused on it
    (`unknown-lane-project`) and nothing is created; a lane that names no project takes an item
    of any project of the workspace, as before (SY-DEC-011, fact 3)."""
    bound = load(LANE_TEXT.replace("slots = 2", 'slots = 2\nprojects = ["walwarden"]'))
    unbound = load(LANE_TEXT.replace('lane = "walwarden"', 'lane = "open"'))
    assert (bound.projects, unbound.projects) == (("walwarden",), ())

    async def scenario() -> None:
        async with admitting([bound, unbound]) as (api, engine):
            for pid in ("canary", "walwarden"):
                api.insert("project", project(pid))
            before = rows(api)
            canary = body("CANARY-1", project_id="canary")
            refused = api.ws("POST", "/items", "operator", canary)
            assert rules(refused) == ["unknown-lane-project"]
            assert "'walwarden'" in refused.body["reasons"][0]
            assert rows(api) == before and await unknown(engine, "CANARY-1")
            # Given with other failures, it is one reason among all of them.
            also = api.ws("POST", "/items", "operator", {**canary, "needs": ["secret:"]})
            assert rules(also) == ["malformed-need", "unknown-lane-project"]
            # An item of the project the lane names is admitted on it.
            own = api.ws("POST", "/items", "operator", body("WAL-1", project_id="walwarden"))
            assert own.status == 201, own.body
            # A lane that names no project takes the canary item, as every lane did before.
            opened = api.ws("POST", "/items", "operator", {**canary, "lane": "open"})
            assert opened.status == 201, opened.body
            assert rows(api)["item"] == before["item"] + 2

    asyncio.run(scenario())


@requires_postgres
def test_an_item_on_a_base_the_lane_does_not_list_is_refused() -> None:
    """an item on a lane with bases = ["main"] naming base wardlight/staging is refused 422
    undeclared-base and nothing is created

    A lane that lists its bases takes an item only on one of them: merging into another branch
    could start that branch's own workflows on runners the lane's runner-pool does not choose
    (SY-LANE-BASE-ALLOWLIST). An item with the default base, main, is admitted on it."""
    fenced = load(LANE_TEXT.replace("slots = 2", 'slots = 2\nbases = ["main"]'))
    assert fenced.bases == ("main",)

    async def scenario() -> None:
        async with admitting([fenced]) as (api, engine):
            before = rows(api)
            staging = body("STAGING-1", base="wardlight/staging")
            refused = api.ws("POST", "/items", "operator", staging)
            assert rules(refused) == ["undeclared-base"]
            assert "'wardlight/staging'" in refused.body["reasons"][0]
            assert rows(api) == before and await unknown(engine, "STAGING-1")
            # Given with other failures, it is one reason among all of them.
            also = api.ws("POST", "/items", "operator", {**staging, "needs": ["secret:"]})
            assert rules(also) == ["malformed-need", "undeclared-base"]
            assert rows(api) == before
            # The default base, and main named, are admitted on it.
            default = api.ws("POST", "/items", "operator", body("MAIN-1"))
            assert default.status == 201, default.body
            named = api.ws("POST", "/items", "operator", body("MAIN-2", base="main"))
            assert named.status == 201, named.body
            assert rows(api)["item"] == before["item"] + 2

    asyncio.run(scenario())


@requires_postgres
def test_a_lane_without_bases_admits_any_base() -> None:
    """a lane without bases admits any base as before"""
    assert LANE.bases == ()

    async def scenario() -> None:
        async with admitting() as (api, engine):
            for item, base in (("ANY-1", "wardlight/staging"), ("ANY-2", "main")):
                reply = api.ws("POST", "/items", "operator", body(item, base=base))
                assert reply.status == 201, reply.body
                assert not await unknown(engine, item)

    asyncio.run(scenario())


def test_a_lanes_bases_are_distinct_branch_names() -> None:
    """A lane file's bases, when given, list at least one branch name, each once: any name
    `git check-ref-format --branch` takes, and none it refuses."""
    listed = '["main", "release/1.2", "release/v1+hotfix", "équipe/main"]'
    with_bases = load(LANE_TEXT.replace("slots = 2", f"slots = 2\nbases = {listed}"))
    assert with_bases.bases == ("main", "release/1.2", "release/v1+hotfix", "équipe/main")
    refused = ['["a..b"]', '["x/"]', '["-x"]', '["a b"]', '["a:b"]', '["a@{b"]', '["HEAD"]']
    refused += ['["x.lock"]', '["a/.b"]', '["a//b"]', '["x."]', '["a~b"]', '["a\\\\b"]']
    for bad in ("[]", '["main", "main"]', '"main"', "[1]", *refused):
        try:
            load(LANE_TEXT.replace("slots = 2", f"slots = 2\nbases = {bad}"))
        except CapabilityError as error:
            assert error.rule == "malformed-file", bad
        else:
            raise AssertionError(f"bases = {bad} was loaded")


@requires_postgres
def test_an_admitted_item_has_its_spec_lane_and_needs_stored_and_its_workflow_started() -> None:
    """An admitted item has its spec, lane and needs stored and its workflow started."""

    async def scenario() -> None:
        async with admitting() as (api, engine):
            connect = functools.partial(psycopg.connect, api.conninfo)
            api.insert(
                "milestone",
                {"id": "ms-1", "workspace_id": WS, "project_id": "proj-a", "name": "First"},
            )
            asked = body(
                needs=["secret:MODEL_API_KEY", "service:cluster-api"],
                blocked_by=[ITEM],
                base="release",
                risk_tier="high",
                milestone_id="ms-1",
            )
            reply = api.ws("POST", "/items", "grooming-agent", asked)
            assert reply.status == 201, reply.body
            assert reply.body["workflow_id"] == workflow_id(WS, "ITEM-1")
            stored = Items(connect).spec(WS, "ITEM-1")
            assert (stored.lane, stored.repository, stored.base) == (
                "walwarden",
                "walwarden/app",
                "release",
            )
            # The repository is a need too, so preflight exercises it; then the listed ones.
            assert stored.needs == (
                "repository:walwarden/app",
                "secret:MODEL_API_KEY",
                "service:cluster-api",
            )
            assert stored.spec == SPEC and stored.title == "Count to ten"
            queue = api.ws("GET", "/projects/proj-a/queue", "viewer").body["items"]
            row = next(each for each in queue if each["id"] == "ITEM-1")
            assert (row["blocked_by"], row["risk_tier"], row["milestone_id"], row["state"]) == (
                [ITEM],
                "high",
                "ms-1",
                None,
            )
            # The workflow is started in the engine, with no worker running yet.
            recorded = await engine.recorded(workflow_id(WS, "ITEM-1"))
            assert recorded.status == "running"
            # A worker that comes up finds it and records its first state: the queue.
            owners = Owners(script={"admitted": [SILENT]})
            registry = Registry()
            # Admitted with no adopted table: the shipped one, which plans first (G3).
            planned = [*verify_table().states.values(), *shipped().states.values()]
            by_owner = {s.owner: owners.owner for s in planned if s.owner}
            register(registry, owners=by_owner, decide=owners.decide, record=Ledger(connect).record)
            worker = asyncio.create_task(engine.run_worker(registry))
            try:
                await until(
                    lambda: asyncio.to_thread(Items(connect).open_stays),
                    lambda stays: [stay["item"] for stay in stays] == ["ITEM-1"],
                    "ITEM-1 in the queue",
                )
                # Recorded first, then planned, then the queue's owner is asked.
                await until(
                    lambda: asyncio.sleep(0, [c["state"] for c in owners.calls]),
                    lambda states: "admitted" in states,
                    "the scheduler asked",
                )
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            planning, call = owners.calls
            assert (planning["item"], planning["state"]) == ("ITEM-1", "planning")
            assert (call["item"], call["tenant"], call["state"]) == ("ITEM-1", WS, "admitted")
            # Admission is the caller's act: it is in the audit log.
            with connect() as conn:
                audited = conn.execute(
                    "SELECT doc -> 'actor' ->> 'kind', doc -> 'after' ->> 'lane'"
                    " FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'item'"
                ).fetchall()
            assert audited == [("agent", "walwarden")]

    asyncio.run(scenario())


@requires_postgres
def test_get_item_returns_the_spec_lane_repository_links_and_state_of_an_item() -> None:
    """getItem returns the spec, lane, repository, links and state of an item: enough to file
    the item again under another id."""

    async def scenario() -> None:
        async with admitting() as (api, engine):
            connect = functools.partial(psycopg.connect, api.conninfo)
            api.insert(
                "milestone",
                {"id": "ms-1", "workspace_id": WS, "project_id": "proj-a", "name": "First"},
            )
            asked = body(
                needs=["secret:MODEL_API_KEY"],
                blocked_by=[ITEM],
                base="release",
                risk_tier="high",
                milestone_id="ms-1",
            )
            assert api.ws("POST", "/items", "operator", asked).status == 201
            second = api.ws("POST", "/items", "operator", body("ITEM-2", blocked_by=["ITEM-1"]))
            assert second.status == 201, second.body
            read = api.ws("GET", "/items/ITEM-1", "viewer")
            assert read.status == 200, read.body
            admitted_with = {
                **asked,
                # The repository is stored as a need too; admitting the list again is the same.
                "needs": ["repository:walwarden/app", "secret:MODEL_API_KEY"],
            }
            assert {key: read.body[key] for key in admitted_with} == admitted_with
            assert (read.body["blocked_by"], read.body["blocks"]) == ([ITEM], ["ITEM-2"])
            assert read.body["workflow_id"] == workflow_id(WS, "ITEM-1")
            # Not started yet: no state. Once its workflow records one, the read shows it,
            # from the projection.
            assert (read.body["state"], read.body["state_kind"], read.body["detail"]) == (
                None,
                None,
                {},
            )
            owners = Owners(script={"admitted": [SILENT, SILENT]})
            registry = Registry()
            # Admitted with no adopted table: the shipped one, which plans first (G3).
            planned = [*verify_table().states.values(), *shipped().states.values()]
            by_owner = {s.owner: owners.owner for s in planned if s.owner}
            register(registry, owners=by_owner, decide=owners.decide, record=Ledger(connect).record)
            worker = asyncio.create_task(engine.run_worker(registry))
            try:
                await until(
                    lambda: asyncio.to_thread(Items(connect).open_stays),
                    lambda stays: (
                        {(stay["item"], stay["state"]) for stay in stays}
                        == {("ITEM-1", "admitted"), ("ITEM-2", "admitted")}
                    ),
                    "both items in the queue",
                )
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            now = api.ws("GET", "/items/ITEM-1", "conductor").body
            table = verify_table().state("admitted")
            assert (now["state"], now["state_kind"], now["owner"], now["reason"]) == (
                "admitted",
                "queue",
                table.owner,
                table.reason,
            )
            assert now["limit"] == "none" and now["entered_at"]
            # What was read is what admission takes: the same item is filed under a new id
            # from the read alone, and reads back the same.
            keys = set(asked) - {"id"}
            refiled = {"id": "ITEM-1b", **{key: now[key] for key in keys}}
            assert api.ws("POST", "/items", "operator", refiled).status == 201
            again = api.ws("GET", "/items/ITEM-1b", "viewer").body
            assert {key: again[key] for key in keys} == {key: now[key] for key in keys}
            # An item this workspace does not have is not found, and a role outside the
            # operation's set reads nothing.
            assert api.ws("GET", "/items/NOPE", "viewer").status == 404
            assert api.ws("GET", "/items/ITEM-1", "sensor").status == 403
            assert api.ws("GET", "/items/ITEM-1").status == 401

    asyncio.run(scenario())


def enter(ledger: Ledger, tenant: str, item: str, sequence: int, state: str) -> None:
    """Record that `item` entered `state`, as its workflow would."""
    declared = verify_table().state(state)
    ledger.record(
        {
            "item": item,
            "tenant": tenant,
            "sequence": sequence,
            "state": state,
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": datetime.now(UTC).isoformat(),
            "from_state": None if sequence == 1 else "admitted",
            "from_kind": None if sequence == 1 else "queue",
            "cause": "start" if sequence == 1 else "outcome",
        }
    )


def listed(api: Api, project: str, role: str = "viewer", query: str = "") -> list[dict[str, Any]]:
    """Every item listItems returns for `project`, page after page."""
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        after = f"&cursor={cursor}" if cursor else ""
        reply = api.ws("GET", f"/projects/{project}/items?limit=2{query}{after}", role)
        assert reply.status == 200, reply.body
        assert len(reply.body["items"]) <= 2
        items += reply.body["items"]
        cursor = reply.body.get("next_cursor")
        if cursor is None:
            return items


@requires_postgres
def test_list_items_returns_every_item_of_the_project_with_its_state() -> None:
    """listItems returns every item of the project with its state, ended items included, and
    nothing of another project."""

    async def scenario() -> None:
        async with admitting() as (api, _engine):
            ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
            for item in ("MERGED", "WITHDRAWN", "BUILDING", "WAITING"):
                assert api.ws("POST", "/items", "operator", body(item)).status == 201
            # As their workflows would record them: one merged, one withdrawn, one at work.
            for item, last in (("MERGED", "merged"), ("WITHDRAWN", "withdrawn")):
                enter(ledger, WS, item, 1, "admitted")
                enter(ledger, WS, item, 2, last)
            enter(ledger, WS, "BUILDING", 1, "admitted")
            enter(ledger, WS, "BUILDING", 2, "building")
            # Items of another project and of another workspace, one of them ended too.
            ledger.create_item(tenant=WS, item="ELSEWHERE", project="proj-b", title="Not ours")
            enter(ledger, WS, "ELSEWHERE", 1, "admitted")
            enter(ledger, WS, "ELSEWHERE", 2, "withdrawn")
            ledger.create_item(tenant=OTHER_WS, item="THEIRS", project="proj-a", title="Theirs")
            enter(ledger, OTHER_WS, "THEIRS", 1, "admitted")
            enter(ledger, OTHER_WS, "THEIRS", 2, "merged")

            # The queue leaves the ended items out; the list keeps them.
            queue = api.ws("GET", "/projects/proj-a/queue", "viewer").body["items"]
            assert {row["id"] for row in queue} == {ITEM, "BUILDING", "WAITING"}
            items = listed(api, "proj-a")
            assert [(row["id"], row["state"], row["state_kind"], row["lane"]) for row in items] == [
                (ITEM, None, None, None),  # the harness's item, never admitted with a spec
                ("MERGED", "merged", "terminal", "walwarden"),
                ("WITHDRAWN", "withdrawn", "terminal", "walwarden"),
                ("BUILDING", "building", "work", "walwarden"),
                ("WAITING", None, None, "walwarden"),
            ]
            by_id = {row["id"]: row for row in items}
            assert by_id["WITHDRAWN"]["repository"] == "walwarden/app"
            assert by_id["WITHDRAWN"]["entered_at"] and by_id["WAITING"]["entered_at"] is None
            # Each listed item is the one getItem reads.
            got = api.ws("GET", "/items/WITHDRAWN", "viewer").body
            assert {key: got[key] for key in by_id["WITHDRAWN"]} == by_id["WITHDRAWN"]

            # Only the items that ended, and only those of one other kind.
            assert [row["id"] for row in listed(api, "proj-a", query="&state_kind=terminal")] == [
                "MERGED",
                "WITHDRAWN",
            ]
            assert [row["id"] for row in listed(api, "proj-a", query="&state_kind=work")] == [
                "BUILDING"
            ]
            # Every kind the state table has can be asked for; nothing else can.
            kinds = {state.kind for state in verify_table().states.values()}
            assert kinds <= set(handlers.STATE_KINDS)
            bad = api.ws("GET", "/projects/proj-a/items?state_kind=ended", "viewer")
            assert bad.status == 400, bad.body

            # The other project lists its own item alone; the other workspace's is in neither.
            assert [row["id"] for row in listed(api, "proj-b", "admin")] == ["ELSEWHERE"]
            assert listed(api, "no-such-project") == []
            # A project-confined token lists its own project only; roles outside the set none.
            assert len(listed(api, "proj-a", "grooming-agent")) == len(items)
            assert api.ws("GET", "/projects/proj-b/items", "grooming-agent").status == 403
            assert api.ws("GET", "/projects/proj-a/items", "sensor").status == 403
            assert api.ws("GET", "/projects/proj-a/items").status == 401

    asyncio.run(scenario())


@requires_postgres
def test_admitting_the_same_item_again_changes_nothing_and_another_spec_is_refused() -> None:
    """Admission is idempotent on the item id: the same content again answers the item and
    writes nothing; other content under the id is refused, and what is stored stays."""

    async def scenario() -> None:
        async with admitting() as (api, engine):
            first = api.ws("POST", "/items", "operator", body(needs=["secret:MODEL_API_KEY"]))
            assert first.status == 201, first.body
            after = rows(api)
            again = api.ws("POST", "/items", "operator", body(needs=["secret:MODEL_API_KEY"]))
            assert (again.status, again.body) == (200, first.body)
            changes: list[dict[str, Any]] = [
                {"spec": {**SPEC, "outcome": "the widget counts to eleven"}},
                {"needs": []},
                {"title": "Another title"},
                {"blocked_by": [ITEM]},
            ]
            for change in changes:
                other = api.ws(
                    "POST", "/items", "operator", {**body(needs=["secret:MODEL_API_KEY"]), **change}
                )
                assert (other.status, other.body["reason_code"]) == (409, "different_item"), change
            assert rows(api) == after
            stored = Items(functools.partial(psycopg.connect, api.conninfo)).spec(WS, "ITEM-1")
            assert stored.spec == SPEC and stored.title == "Count to ten"
            assert (await engine.recorded(workflow_id(WS, "ITEM-1"))).status == "running"
            # An item that was not admitted (the harness's own, created with no spec) cannot
            # be taken over by admitting its id.
            taken = api.ws("POST", "/items", "operator", body(ITEM))
            assert taken.status == 409, taken.body

    asyncio.run(scenario())


@requires_postgres
def test_admission_is_confined_to_its_roles_and_to_a_tokens_project() -> None:
    for api in running_api():
        assert api.ws("POST", "/items", "viewer", body()).status == 403
        assert api.ws("POST", "/items", "conductor", body()).status == 403
        elsewhere = api.ws("POST", "/items", "grooming-agent", body(project_id="proj-b"))
        assert (elsewhere.status, elsewhere.body["reason_code"]) == (403, "project_scope")


@requires_postgres
def test_an_engine_that_does_not_take_the_start_leaves_no_item_behind() -> None:
    """With no engine to start the workflow in, admission answers 503 and nothing is stored;
    so does a service that runs without a kernel."""
    blocking = BlockingEngine("127.0.0.1:1", timeout_seconds=5.0)  # nothing listens there

    def start(tenant: str, item: str, risk_tier: str, table: StateTable) -> None:
        blocking.call(
            lambda e: start_item(e, item, tenant=tenant, risk_tier=risk_tier, table=table)
        )

    try:
        for api in running_api(kernel=handlers.Kernel({LANE.name: LANE}, start)):
            before = rows(api)
            reply = api.ws("POST", "/items", "operator", body())
            assert (reply.status, reply.body["reason_code"]) == (503, "engine"), reply.body
            assert rows(api) == before
    finally:
        blocking.close()
    for api in running_api(kernel=None):
        before = rows(api)
        reply = api.ws("POST", "/items", "operator", body())
        assert (reply.status, reply.body["reason_code"]) == (503, "engine"), reply.body
        assert rows(api) == before


@requires_postgres
def test_an_item_is_started_on_its_lanes_check_limit_when_it_has_one() -> None:
    """Admission starts an item of a lane with a check-limit on a table whose checking limit is
    the lane's, and an item of a lane declaring none on the table's own."""
    from datetime import timedelta

    from tests.api_harness import FakeStarts

    long_lane = replace(LANE, name="slowlane", check_limit=timedelta(minutes=150))
    starts = FakeStarts()
    kernel = handlers.Kernel({LANE.name: LANE, long_lane.name: long_lane}, starts)
    for api in running_api(kernel=kernel):
        assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 201
        slow = api.ws("POST", "/items", "operator", body("ITEM-2", lane="slowlane"))
        assert slow.status == 201, slow.body
    limits = {item: t.states["checking"].limit for item, t in starts.tables.items()}
    assert limits["ITEM-1"] is not None and limits["ITEM-1"].duration == timedelta(minutes=10)
    assert limits["ITEM-2"] is not None and limits["ITEM-2"].duration == timedelta(minutes=150)


def test_an_item_id_must_be_usable_in_a_branch_name() -> None:
    """`sortyard/<id>` must be a ref name git accepts (git-check-ref-format) and not look like
    an option: admission refuses an id that is not, before a worker finds out at push."""
    for good in ("ITEM-1", "SORTYARD-176", "a", "group/ITEM-1", "v1.2", "a.b/c_d", "x.locked"):
        assert ref_safe(good), good
    for bad in (
        "a:b", "a..b", "a~1", "a^", "a?", "a*", "a[0]", "a\\b", "a b", "a\tb", "a\x7f",
        "a.lock", "a.lock/b", "a/", "/a", "a//b", ".a", "a/.b", "a.", "-a", "a@{b", "",
    ):  # fmt: skip
        assert not ref_safe(bad), bad
    # Held to git itself for the same names, where git is there to ask.
    if shutil.which("git"):
        for name in ("ITEM-1", "group/ITEM-1", "a:b", "a..b", "a.lock", "a/", "a//b", ".a", "a."):
            asked = subprocess.run(
                ["git", "check-ref-format", f"refs/heads/sortyard/{name}"], check=False
            )
            assert (asked.returncode == 0) == ref_safe(name), name


@requires_postgres
def test_the_api_service_admits_on_its_own_configuration(tmp_path: pathlib.Path) -> None:
    """The service built from `Config` alone (an engine target and a lanes directory, as the
    chart sets them) loads the lanes, connects to the engine and admits: the wiring a
    deployment runs, with nothing handed in."""
    (tmp_path / "walwarden.toml").write_text(LANE_TEXT)

    async def scenario() -> None:
        async with local_engine() as local:
            for seeded in running_api(kernel=None):
                config = api_service.Config(
                    host="127.0.0.1",
                    port=0,
                    database_host=os.environ["PGHOST"],
                    database_port=int(os.environ.get("PGPORT", "5432")),
                    database_name=str(psycopg.conninfo.conninfo_to_dict(seeded.conninfo)["dbname"]),
                    database_user=os.environ["PGUSER"],
                    database_password=os.environ["PGPASSWORD"],
                    engine_target=local.target,
                    lanes_dir=str(tmp_path),
                )
                server = api_service.make_server(config)
                threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
                try:
                    api = replace(seeded, base=f"http://127.0.0.1:{server.server_address[1]}")
                    reply = await asyncio.to_thread(api.ws, "POST", "/items", "operator", body())
                    assert reply.status == 201, reply.body
                    assert set(server.kernel.lanes) == {"walwarden"}  # type: ignore[union-attr]
                    recorded = await local.engine.recorded(workflow_id(WS, "ITEM-1"))
                    assert recorded.status == "running"
                    # The same service refuses a repository the lane file does not declare.
                    undeclared = body("ITEM-2", repository="walwarden/elsewhere")
                    refused = await asyncio.to_thread(
                        api.ws, "POST", "/items", "operator", undeclared
                    )
                    assert rules(refused) == ["undeclared-need"]
                finally:
                    server.shutdown()
                    server.server_close()

    asyncio.run(scenario())


@requires_postgres
def test_the_api_service_starts_an_item_on_its_lanes_check_limit(tmp_path: pathlib.Path) -> None:
    """Through the service built from `Config` (its own starters, nothing injected): an item of
    a lane declaring check-limit waits in checking on a timer of that limit, one of a lane
    declaring none on the 10m limit."""
    from tests.test_item_workflow import SILENT as QUIET
    from tests.test_item_workflow import Fakes, one_timer
    from tests.test_item_workflow import until as until_idle

    (tmp_path / "walwarden.toml").write_text(
        LANE_TEXT.replace('gap-limit = "2h"\n', "").replace(
            "slots = 2", 'slots = 2\ncheck-limit = "30m"'
        )
    )
    (tmp_path / "plain.toml").write_text(LANE_TEXT.replace('lane = "walwarden"', 'lane = "plain"'))

    async def scenario() -> None:
        fakes = Fakes(script={"checking": [QUIET, QUIET]})
        registry = Registry()
        async with local_engine() as local:
            # Admitted with no adopted table: the shipped one, planning first (G3).
            states = [*verify_table().states.values(), *shipped().states.values()]
            owners = {s.owner: fakes.owner for s in states if s.owner}
            register(registry, owners=owners, decide=fakes.decide, record=fakes.record)
            worker = asyncio.create_task(local.engine.run_worker(registry))
            try:
                for seeded in running_api(kernel=None):
                    config = api_service.Config(
                        host="127.0.0.1",
                        port=0,
                        database_host=os.environ["PGHOST"],
                        database_port=int(os.environ.get("PGPORT", "5432")),
                        database_name=str(
                            psycopg.conninfo.conninfo_to_dict(seeded.conninfo)["dbname"]
                        ),
                        database_user=os.environ["PGUSER"],
                        database_password=os.environ["PGPASSWORD"],
                        engine_target=local.target,
                        lanes_dir=str(tmp_path),
                    )
                    server = api_service.make_server(config)
                    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
                    try:
                        api = replace(seeded, base=f"http://127.0.0.1:{server.server_address[1]}")
                        for item, lane, limit in (
                            ("ITEM-1", "walwarden", timedelta(minutes=30)),
                            ("ITEM-2", "plain", timedelta(minutes=10)),
                        ):
                            asked = body(item, lane=lane)
                            reply = await asyncio.to_thread(
                                api.ws, "POST", "/items", "operator", asked
                            )
                            assert reply.status == 201, reply.body
                            identifier = workflow_id(WS, item)

                            async def read(identifier: str = identifier) -> Any:
                                return await local.engine.recorded(identifier)

                            def waiting(r: Any, item: str = item) -> bool:
                                return bool(
                                    r.idle
                                    and fakes.states()[-1:] == ["checking"]
                                    and any(c["item"] == item for c in fakes.calls_for("checking"))
                                )

                            recorded = await until_idle(read, waiting, f"{item} in checking")
                            one_timer(recorded, limit)
                    finally:
                        server.shutdown()
                        server.server_close()
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


@requires_postgres
def test_a_project_token_replaces_only_what_waits_on_it_within_its_project() -> None:
    """A token confined to proj-a may not admit a replacement that would move the link of an
    item of proj-b: refused (403, naming that item), and no link moves. A workspace-wide
    operator's replacement moves every link, across projects."""
    for api in running_api(kernel=handlers.Kernel({LANE.name: LANE}, lambda *_: None)):
        assert api.ws("POST", "/items", "operator", body("OLD")).status == 201
        for item, project_id in (("MINE", "proj-a"), ("THEIRS", "proj-b")):
            asked = body(item, project_id=project_id, blocked_by=["OLD"])
            assert api.ws("POST", "/items", "operator", asked).status == 201
        ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
        for sequence, state in enumerate(("admitted", "decision", "withdrawn"), start=1):
            enter(ledger, WS, "OLD", sequence, state)

        def waits_on(conninfo: str = api.conninfo) -> dict[str, str]:
            with psycopg.connect(conninfo) as conn:
                found = conn.execute("SELECT item_id, blocked_by FROM sortyard.item_link")
                return dict(found.fetchall())

        before = rows(api)
        refused = api.ws("POST", "/items", "grooming-agent", body("NEW", replaces="OLD"))
        assert (refused.status, refused.body["reason_code"]) == (403, "project_scope")
        assert "THEIRS" in refused.body["detail"] and "MINE" not in refused.body["detail"]
        assert waits_on() == {"MINE": "OLD", "THEIRS": "OLD"}
        assert rows(api) == before  # nothing admitted
        assert api.ws("POST", "/items", "operator", body("NEW", replaces="OLD")).status == 201
        assert waits_on() == {"MINE": "NEW", "THEIRS": "NEW"}


@requires_postgres
def test_a_spec_whose_feasibility_names_what_does_not_exist_is_admitted_with_a_warning() -> None:
    """a spec whose feasibility list names a nonexistent operation or schema field, or is
    malformed, is admitted: its infeasible-ref and bad-feasibility reasons are warnings
    (`admission.warnings`, sy-admission-checks-warn), never refusals; its other refusals read
    as before

    A caller files items over POST /items."""
    feasible = ["op:admitItem", "field:Task.body", "adds: the field this item introduces"]
    nowhere = "op:getThroughputBars"

    async def scenario() -> None:
        async with admitting() as (api, _engine):
            for n, ref in enumerate((nowhere, "field:Task", "op: admitItem")):
                spec = {**SPEC, "feasibility": [*feasible, ref]}
                reply = api.ws("POST", "/items", "operator", body(f"FEAS-W{n}", spec=spec))
                assert reply.status == 201, reply.body
                assert admission.warnings(spec) == [
                    f"infeasible-ref: {ref} is not an operation in permissions.OPERATIONS"
                    " or a field in models/schemas.json"
                ]
            spec = {**SPEC, "feasibility": "op:admitItem"}
            reply = api.ws("POST", "/items", "operator", body("FEAS-B", spec=spec))
            assert reply.status == 201, reply.body
            assert [w.split(":")[0] for w in admission.warnings(spec)] == ["bad-feasibility"]
            # The mechanical refusals stand, without the feasibility warnings among them.
            spec = {"notes": "no outcome", "feasibility": [nowhere, "?"]}
            reply = api.ws("POST", "/items", "operator", body(spec=spec, blocked_by=["NOPE"]))
            assert rules(reply) == ["no-acceptance-test", "unresolved-link"]

    asyncio.run(scenario())


def test_the_feasibility_validator_resolves_against_the_operations_and_the_packaged_schemas() -> (
    None
):
    """the feasibility validator resolves op: references against permissions.OPERATIONS and
    field: references against the packaged models/schemas.json, rejects a malformed
    feasibility value with bad-feasibility, and returns all reasons together rather than only
    the first"""
    known = admission.shipped_known()
    assert known.operations == frozenset(OPERATIONS)
    # A schema is named by its title or its file's stem; inherited properties count.
    assert {"Task.body", "task.body", "Agent.harness", "Agent.version"} <= known.fields
    resolving = [f"op:{op}" for op in OPERATIONS] + [f"field:{f}" for f in sorted(known.fields)]
    assert admission.feasibility_reasons({"feasibility": resolving}, known) == []
    assert admission.feasibility_reasons({**SPEC}, known) == []
    assert admission.feasibility_reasons({"feasibility": []}, known) == []
    reasons = admission.feasibility_reasons(
        {"feasibility": ["op:noSuchOp", "adds:op:noSuchOp", "field:Task.nope", 7, "x:y"]}, known
    )
    assert [reason.split(":")[0] for reason in reasons] == [
        "infeasible-ref",
        "infeasible-ref",
        "bad-feasibility",
        "bad-feasibility",
    ]
    assert reasons[0] == (
        "infeasible-ref: op:noSuchOp is not an operation in permissions.OPERATIONS"
        " or a field in models/schemas.json"
    )
    # A mapping {kind, ref} is a reference too.
    mapped = [{"kind": "op", "ref": "admitItem"}, {"kind": "field", "ref": "Task.body"}]
    assert admission.feasibility_reasons({"feasibility": mapped}, known) == []
    for bad in ("op:admitItem", {"op": "admitItem"}, None):
        assert [r.split(":")[0] for r in admission.feasibility_reasons({"feasibility": bad})] == [
            "bad-feasibility"
        ]
    # A caller that gives nothing known resolves against the shipped catalogs.
    assert admission.feasibility_reasons({"feasibility": resolving}) == []
    # Nothing is trimmed: a mapping's ref is matched exactly too, and named as submitted.
    spaced = [{"kind": "op", "ref": "admitItem "}, {"kind": "field", "ref": " Task.body"}]
    assert admission.feasibility_reasons({"feasibility": spaced}) == [
        "infeasible-ref: op:admitItem  is not an operation in permissions.OPERATIONS"
        " or a field in models/schemas.json",
        "infeasible-ref: field: Task.body is not an operation in permissions.OPERATIONS"
        " or a field in models/schemas.json",
    ]


@requires_postgres
def test_a_direct_caller_of_check_and_admit_is_warned_not_refused_of_feasibility() -> None:
    """A caller of the kernel's admission.check and admission.admit gets no refusal for a
    feasibility reference that resolves to nothing: admission.warnings names it, resolved
    against permissions.OPERATIONS and the packaged models/schemas.json."""
    lanes = {LANE.name: LANE}

    def asked(item: str, feasibility: list[Any]) -> admission.Admission:
        return admission.Admission(
            tenant=WS,
            item=item,
            project="proj-a",
            title="Count to ten",
            lane=LANE.name,
            repository="walwarden/app",
            spec={**SPEC, "feasibility": feasibility},
        )

    known = ["op:admitItem", "field:Task.body", "adds:op:getThroughputBars"]
    for api in running_api(kernel=handlers.Kernel(lanes, lambda *_: None)):
        with psycopg.connect(api.conninfo) as conn:
            assert admission.check(conn, lanes, asked("DIRECT-1", known)) == []
            for ref in ("op:getThroughputBars", " op:admitItem", "field:Task.body "):
                odd = asked("DIRECT-2", [*known, ref])
                assert admission.check(conn, lanes, odd) == []
                assert [w.split(":")[0] for w in admission.warnings(odd.spec)] == [
                    "bad-feasibility" if ref.startswith(" ") else "infeasible-ref"
                ], ref
        with psycopg.connect(api.conninfo) as conn:
            assert admission.admit(conn, lanes, asked("DIRECT-1", known)) is True
        stored = Items(functools.partial(psycopg.connect, api.conninfo)).spec(WS, "DIRECT-1")
        assert stored.spec["feasibility"] == known


NO_NAMED_CASES = (
    "no-named-cases: a platform spec must name its cases; an open-ended spec (a guard with no"
    " finite list of cases, like D2) is not bounded"
)
NO_OUT_OF_SCOPE = (
    "no-out-of-scope: a platform spec must state what it will not do (an OUT OF SCOPE entry)"
)
BOUNDED = [
    "CASE 1. The widget counts to ten.",
    "OUT OF SCOPE (not findings of this item): counting past ten.",
]


@requires_postgres
def test_a_platform_spec_without_named_cases_or_an_out_of_scope_entry_is_admitted_warned() -> None:
    """admission admits a runner:platform spec that names no cases (no-named-cases) or names
    cases but no out-of-scope entry (no-out-of-scope): those are warnings, never refusals
    (sy-admission-checks-warn), and its spec is stored unchanged

    A caller files items over POST /items."""

    async def scenario() -> None:
        async with admitting() as (api, _engine):
            for n, cases in enumerate((None, "CASE 1. one", [], ["the widget counts"], [7])):
                spec: dict[str, Any] = {**SPEC, "runner": "platform"}
                if cases is not None:
                    spec["cases"] = cases
                reply = api.ws("POST", "/items", "operator", body(f"OPEN-{n}", spec=spec))
                assert reply.status == 201, (cases, reply.body)
                assert NO_NAMED_CASES in admission.warnings(spec), cases
            spec = {**SPEC, "runner": "platform", "cases": BOUNDED[:1]}
            reply = api.ws("POST", "/items", "operator", body("NOSCOPE-1", spec=spec))
            assert reply.status == 201, reply.body
            assert admission.warnings(spec) == [NO_OUT_OF_SCOPE]
            stored = Items(functools.partial(psycopg.connect, api.conninfo)).spec(WS, "NOSCOPE-1")
            assert stored.spec == spec
            spec = {**SPEC, "runner": "platform", "cases": BOUNDED}
            reply = api.ws("POST", "/items", "operator", body("PLAT-1", spec=spec))
            assert reply.status == 201, reply.body
            assert admission.warnings(spec) == []

    asyncio.run(scenario())


@requires_postgres
def test_a_spec_not_for_the_platform_runner_admits_unchanged_and_reasons_come_together() -> None:
    """a spec that is not runner:platform admits unchanged and every existing admission test
    passes, and the refusals are returned together rather than only the first, with the
    consistency reasons as warnings beside them"""

    async def scenario() -> None:
        async with admitting() as (api, _engine):
            # Another runner: no cases asked of it (no runner at all takes the lane's default).
            for item, extra in (("LOCAL-1", {"runner": "local"}), ("NONE-1", {})):
                spec = {**SPEC, **extra}
                reply = api.ws("POST", "/items", "operator", body(item, spec=spec))
                assert reply.status == 201, reply.body
            bare = {key: value for key, value in SPEC.items() if key != "runner"}
            reply = api.ws("POST", "/items", "operator", body("BARE", spec=bare))
            assert reply.status == 201, reply.body
            plain = api.ws(
                "POST",
                "/items",
                "operator",
                body("PLAIN-2", spec={**SPEC, "runner": "local"}, blocked_by=["NOPE"]),
            )
            assert plain.body["reasons"] == [
                "unresolved-link: blocked_by 'NOPE' is not an item it can wait on"
            ]
            # Every reason at once: consistency alongside the spec's other failures.
            spec = {"runner": "platform", "feasibility": ["op:noSuchOp"]}
            reply = api.ws("POST", "/items", "operator", body(spec=spec, blocked_by=["NOPE"]))
            assert rules(reply) == ["no-acceptance-test", "unresolved-link"]
            assert [w.split(":")[0] for w in admission.warnings(spec)] == [
                "no-outcome",
                "infeasible-ref",
                "no-named-cases",
                "no-out-of-scope",
            ]
            # Direct callers get the same reasons from the kernel.
            assert admission.consistency_reasons({"runner": "local"}) == []
            assert admission.consistency_reasons({"runner": "platform", "cases": BOUNDED}) == []

    asyncio.run(scenario())


# sy-noncode-route: the non-code workflow's admission (CASE 8, 9, 11). A spec marked
# `"workflow": "noncode"` is admitted only under a table with the non-code route, and only when it
# declares no doctrine hold; a spec never carries a deliverable; an unmarked item is unchanged.
NONCODE = {
    "runner": "platform",
    "workflow": "noncode",
    "outcome": "a written answer to the question",
    "acceptance": [{"test": "artifact:answer", "name": "the answer"}],
}
RISKY = {
    **SPEC,
    "runner": "platform",
    "holds": ["R4"],
    "cases": ["CASE 1. the widget counts", "OUT OF SCOPE: `colours`"],
}


@contextmanager
def noncode_api() -> Iterator[tuple[Api, FakeStarts]]:
    """The API with a fake start: proj-a follows noncode-stage, proj-b noncode-stage over the
    design workflow, and the workspace the shipped default."""
    starts = FakeStarts()
    for api in running_api(kernel=handlers.Kernel({LANE.name: LANE}, starts)):
        api.insert("project", project("proj-c"))
        for project_id, follow in (("proj-a", "noncode-stage"), ("proj-b", "noncode-design-stage")):
            made = api.ws(
                "POST",
                "/definitions/state-table/versions",
                "operator",
                {"follow": follow, "project_id": project_id, "reason": "non-code work"},
            )
            assert made.status == 201, made.body
        yield api, starts


def _admit(api: Api, item: str, spec: dict[str, Any], project_id: str = "proj-a") -> Any:
    return api.ws("POST", "/items", "operator", body(item, spec=spec, project_id=project_id))


@requires_postgres
def test_a_held_noncode_spec_is_refused_noncode_holds_before_an_item_exists() -> None:
    """CASE 8: a non-code spec that declares a hold (its holds field, or a line starting
    `Holds: R1`) is refused noncode-holds naming R1, on noncode-stage and on noncode-stage over
    design-stage; no item row is written and no workflow started. amendItem refuses the same hold
    added to a queued non-code item."""
    with noncode_api() as (api, starts):
        before = rows(api)
        held = (
            {**NONCODE, "holds": ["R1"]},
            {**NONCODE, "notes": "about the slots\nHolds: R1"},
        )
        for spec in held:
            for project_id in ("proj-a", "proj-b"):
                reply = _admit(api, "NC-HELD", spec, project_id)
                assert "noncode-holds" in rules(reply), reply.body
                assert "R1" in reply.body["detail"]
                assert "needs-local-agent" not in rules(reply)
        assert rows(api) == before
        assert starts.sent == []
        # A queued non-code item: the same hold added by an amendment is refused.
        assert _admit(api, "NC-1", NONCODE).status == 201
        amended = api.ws(
            "POST",
            "/items/NC-1/inputs",
            "operator",
            {"reason": "it holds R1", "spec": {**NONCODE, "holds": ["R1"]}},
        )
        assert amended.status == 422 and "noncode-holds" in amended.body["detail"], amended.body
        # A marked item admitted bounded by its deliverable: no CASE or OUT OF SCOPE entries.
        assert "drafting" in starts.tables["NC-1"].states


@requires_postgres
def test_a_risky_change_goes_drafting_then_designing_under_noncode_over_design() -> None:
    """CASE 8: a platform change spec (unmarked) holding R4 is admitted with no
    needs-local-agent reason under noncode-stage over design-stage (designs_risky sees through
    drafting's change edge to the designer), and is refused needs-local-agent under
    noncode-stage over the shipped table, as today."""
    with noncode_api() as (api, starts):
        reply = _admit(api, "RISKY-B", RISKY, "proj-b")
        assert reply.status == 201, reply.body
        table = starts.tables["RISKY-B"]
        assert table.states["drafting"].next["change"] == "designing"
        assert admission.designs_risky(table)
        refused = _admit(api, "RISKY-A", RISKY, "proj-a")
        assert rules(refused) == ["needs-local-agent"]


@requires_postgres
def test_a_deliverable_is_reserved_and_noncode_needs_a_noncode_stage() -> None:
    """CASE 9 and 11: admitItem and amendItem refuse a spec carrying deliverable
    (reserved-deliverable); a non-code spec on a project whose table has no drafting is refused
    no-noncode-stage, and an unmarked item there is admitted as before."""
    with noncode_api() as (api, starts):
        for project_id in ("proj-a", "proj-c"):
            reply = _admit(api, "NC-D", {**SPEC, "deliverable": {"text": "x"}}, project_id)
            assert "reserved-deliverable" in rules(reply), reply.body
        assert _admit(api, "PLAIN", SPEC).status == 201
        amended = api.ws(
            "POST",
            "/items/PLAIN/inputs",
            "operator",
            {"reason": "given", "spec": {**SPEC, "deliverable": {"text": "x"}}},
        )
        assert amended.status == 422 and "reserved-deliverable" in amended.body["detail"]
        # CASE 11: a project that does not follow noncode-stage (the workspace default).
        reply = _admit(api, "NC-X", NONCODE, "proj-c")
        assert rules(reply) == ["no-noncode-stage"]
        assert "NC-X" not in starts.sent
        assert _admit(api, "PLAIN-X", SPEC, "proj-c").status == 201
        assert "drafting" not in starts.tables["PLAIN-X"].states


# sy-admission-checks-warn (owner I148): admission refuses only mechanical problems; the
# out-of-scope, named-cases, feasibility and consistency checks are warnings, recorded on the
# backlog entry and shown in the item's build brief.
WARNED = {
    **SPEC,
    "runner": "platform",
    "cases": ["CASE 1. The widget counts to ten."],
}


@requires_postgres
def test_admission_refuses_only_mechanical_spec_problems_and_the_rest_are_warnings() -> None:
    """CASE 1: a backlog entry whose platform spec states nothing out of scope is admitted, with
    a no-out-of-scope warning on the entry. CASE 2: one whose acceptance names no test is
    refused (no-acceptance-test, I123) and stays open. CASE 3: the warning is on the entry and in
    the item's build brief.

    A caller writes the entry over POST /backlog and admits it over POST /backlog/{id}/admit;
    the build brief is the one the lane worker gives the item's build Job."""
    from sortyard.lane.jobs import BRIEF_KEY
    from sortyard.lane.worker import Work, WorkerConfig, job_name
    from sortyard.lane.worker import brief as build_brief
    from tests.fake_jobs import FakeCluster
    from tests.test_lane_worker import AGENTS, LANE_SECRET_VALUE, TENANT, World, call

    @dataclass
    class _StoredWorld(World):
        """The lane worker's world, looking each item's spec up where admission stored it."""

        conninfo: str = ""

        def lookup(self, tenant: str, item: str) -> Work:
            items = Items(functools.partial(psycopg.connect, self.conninfo))
            return Work(LANE, "walwarden/app", items.spec(WS, item).spec)

    apis = running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts()))
    api = next(apis)
    try:

        def entry(entry_id: str, spec: dict[str, Any]) -> Any:
            return api.ws(
                "POST",
                "/backlog",
                "operator",
                {
                    "id": entry_id,
                    "project_id": "proj-a",
                    "title": f"Entry {entry_id}",
                    "spec": spec,
                    "lane": LANE.name,
                },
            )

        def admit(entry_id: str) -> Any:
            return api.ws(
                "POST", f"/backlog/{entry_id}/admit", "operator", {"repository": "walwarden/app"}
            )

        # CASE 1: no OUT OF SCOPE entry: admitted, with the warning on the entry.
        created = entry("warn-1", WARNED)
        assert created.status == 201, created.body
        assert created.body["warnings"] == [NO_OUT_OF_SCOPE]
        admitted = admit("warn-1")
        assert admitted.status == 201, admitted.body
        assert admitted.body["entry"]["state"] == "admitted"
        assert admitted.body["entry"]["warnings"] == [NO_OUT_OF_SCOPE]
        shown = api.ws("GET", "/backlog/warn-1", "viewer")
        assert shown.status == 200 and shown.body["warnings"] == [NO_OUT_OF_SCOPE], shown.body
        assert api.ws("GET", "/items/warn-1", "viewer").status == 200

        # CASE 2: acceptance naming no test file: refused (I123), the entry stays open, no item.
        # An entry with an existing test file is not refused because another entry lacks a
        # display name, nor for a missing outcome: those only warn. No runner takes the lane's
        # default (sy-runner-defaults-from-lane).
        no_runner = {key: value for key, value in WARNED.items() if key != "runner"}
        for n, (spec, kind) in enumerate(
            [
                *(
                    (
                        {**SPEC, "runner": "platform", "acceptance": acceptance, "cases": BOUNDED},
                        "no-acceptance-test",
                    )
                    for acceptance in ([], [{"name": "it counts"}], [{"test": " ", "name": "x"}])
                ),
            ]
        ):
            assert entry(f"refuse-{n}", spec).status == 201
            refused = admit(f"refuse-{n}")
            assert rules(refused) == [kind], refused.body
            assert api.ws("GET", f"/backlog/refuse-{n}", "viewer").body["state"] == "open"
            assert api.ws("GET", f"/items/refuse-{n}", "viewer").status == 404
        for n, spec in enumerate((no_runner, {**no_runner, "runner": " "})):
            direct = api.ws("POST", "/items", "operator", body(f"direct-{n}", spec=spec))
            assert direct.status == 201, direct.body
        loose = {
            key: value
            for key, value in {
                **SPEC,
                "runner": "platform",
                "cases": BOUNDED,
                "acceptance": [*SPEC["acceptance"], {"test": "tests/test_more.py"}],
            }.items()
            if key != "outcome"
        }
        assert entry("loose", loose).status == 201
        taken = admit("loose")
        assert taken.status == 201, taken.body
        assert [w.split(":")[0] for w in taken.body["entry"]["warnings"]] == [
            "no-outcome",
            "unnamed-acceptance",
        ]
        # A nonblank path to a file the base does not hold yet is a test file named, admitted:
        # the item's build writes its acceptance test (BUILD_STEPS, one that fails on the base),
        # so admission asks the spec to name one, never the repository to hold it already.
        unwritten = {
            **SPEC,
            "runner": "platform",
            "cases": BOUNDED,
            "acceptance": [{"test": "tests/test_not_written_yet.py", "name": "it counts"}],
        }
        assert entry("unwritten", unwritten).status == 201
        written_later = admit("unwritten")
        assert written_later.status == 201, written_later.body
        assert written_later.body["entry"]["warnings"] == []
        # A refusal recorded before the change, under the old check, for an entry that names a
        # test file and lacks only a display name (now an unnamed-acceptance warning) no longer
        # stands: the unchanged entry is admittable again at once. One naming no test file does.
        legacy = "no-acceptance-test: the spec names no acceptance test (each is {test, name})"
        unnamed = {**loose, "outcome": "the widget counts to ten"}
        untested = {**unnamed, "acceptance": [{"name": "it counts"}]}
        for entry_id, spec in (("legacy-unnamed", unnamed), ("legacy-untested", untested)):
            assert entry(entry_id, spec).status == 201
            with psycopg.connect(api.conninfo) as conn:
                conn.execute(
                    "INSERT INTO sortyard.backlog_admit_refusal"
                    " (workspace_id, entry_id, entry_updated_at, status, reason)"
                    " SELECT workspace_id, id, updated_at, 422, %s FROM sortyard.backlog_entry"
                    " WHERE id = %s",
                    (legacy, entry_id),
                )
        assert api.ws("GET", "/backlog/legacy-unnamed", "viewer").body["admittable"] is True
        held = api.ws("GET", "/backlog/legacy-untested", "viewer").body
        assert held["admittable"] is False, held
        assert [r["reason"] for r in held["admittable_reasons"]] == ["refusal"], held

        # CASE 3: the build brief the lane worker delivers to the admitted item's build Job (its
        # ConfigMap) shows the warning, and a spec of thousands of warnings still fits it.
        many = {
            **WARNED,
            "cases": [
                "OUT OF SCOPE: " + " ".join(f"`w{t}`" for t in range(20)) + ".",
                *(f"CASE {n}. " + " ".join(f"w{t}" for t in range(20)) for n in range(500)),
            ],
        }
        assert entry("warn-many", many).status == 201
        assert admit("warn-many").status == 201
        with FakeCluster() as cluster:
            cluster.add_secret("deploy-token", {"DEPLOY_TOKEN": LANE_SECRET_VALUE})
            cluster.add_secret("model-api-key", {"MODEL_API_KEY": LANE_SECRET_VALUE})
            stored = _StoredWorld(cluster, WorkerConfig(agents=AGENTS), conninfo=api.conninfo)

            def delivered(item: str, dispatch: int) -> dict[str, Any]:
                stored.launcher().launch(call(item, "building", dispatch))
                data = cluster.get("configmap", job_name(TENANT, item, dispatch))["data"]
                assert len(data[BRIEF_KEY].encode()) <= 1_048_576  # what the ConfigMap holds
                return dict(json.loads(data[BRIEF_KEY]))

            made = delivered("warn-1", 1)
            assert "admitted this spec with warnings" in made["text"]
            assert f"- {NO_OUT_OF_SCOPE}" in made["text"]
            crowded = delivered("warn-many", 2)["text"]
            lines = [line for line in crowded.splitlines() if "case-contradicts-scope" in line]
            assert len(lines) == admission.WARNINGS_SHOWN, len(lines)
            assert "more warnings, not shown" in crowded

            # A spec that fills the ConfigMap nearly to its limit: the warnings take only the
            # room the rest of the delivered brief leaves, so its build Job still starts.
            def bare(made: Mapping[str, Any]) -> int:
                """The delivered brief's bytes without its warning lines."""
                lines = made["text"].split("\n")
                at = next(n for n, line in enumerate(lines) if "with warnings" in line)
                end = at + 1
                while end < len(lines) and lines[end].startswith(("- ", "and ")):
                    end += 1
                text = "\n".join(lines[:at] + lines[end:])
                return len(json.dumps({**made, "text": text}, ensure_ascii=False).encode())

            unpadded, counts = bare(delivered("warn-many", 3)), []
            for n, margin in enumerate((300, 1500), start=4):
                full = {**many, "notes": "x" * ((1_048_576 - margin - unpadded) // 2)}
                assert entry(f"warn-full-{n}", full).status == 201
                assert admit(f"warn-full-{n}").status == 201
                filled = delivered(f"warn-full-{n}", n)
                assert 1_048_576 - margin - 100 <= bare(filled) <= 1_048_576 - margin + 100
                text = filled["text"]
                assert "admitted this spec with warnings" in text
                assert "more warnings, not shown" in text
                kept = [line for line in text.splitlines() if "case-contradicts-scope" in line]
                counts.append(len(kept))
            assert 0 < counts[0] < counts[1] < admission.WARNINGS_SHOWN, counts
        # A spec with nothing to warn of has no such lines.
        bounded = {**SPEC, "runner": "platform", "cases": BOUNDED}
        plain = build_brief(
            "build",
            Work(LANE, "walwarden/app", bounded),
            call("warn-2", "building", 1),
            WorkerConfig(agents=AGENTS),
        )
        assert "with warnings" not in plain["text"]
    finally:
        next(apis, None)


# sy-runner-defaults-from-lane (lead decision 2026-12-21, I148, I156): a spec naming no runner is
# admitted on its lane's default runner, the first of the lane file's `runners` (platform when
# it lists none), with one no-runner warning; the admitted spec names that runner.
def no_runner_warning(runner: str) -> str:
    return f"no-runner: took the lane default {runner}"


def runner_lane(name: str, runners: list[str] | None) -> Lane:
    """The walwarden lane file under `name`, listing `runners` (none: no runners list)."""
    text = LANE_TEXT.replace('lane = "walwarden"', f'lane = "{name}"')
    if runners is not None:
        text = text.replace("slots = 2", f"slots = 2\nrunners = {json.dumps(runners)}")
    lane = load(text)
    assert lane.name == name
    return lane


@asynccontextmanager
async def admitting_on(lanes: dict[str, Lane]) -> AsyncIterator[tuple[Api, Engine]]:
    """`admitting`, on the lanes mapping given: a test changes a lane file by replacing it."""
    async with local_engine() as local:
        blocking = BlockingEngine(local.target)

        def start(tenant: str, item: str, risk_tier: str, table: StateTable) -> None:
            blocking.call(
                lambda e: start_item(e, item, tenant=tenant, risk_tier=risk_tier, table=table)
            )

        apis = running_api(signal_item=blocking.signal, kernel=handlers.Kernel(lanes, start))
        try:
            yield next(apis), local.engine
        finally:
            blocking.close()
            next(apis, None)


@requires_postgres
def test_a_spec_naming_no_runner_is_admitted_on_its_lanes_default_runner() -> None:
    """CASE 1: a spec with no runner on a lane listing [platform, local-agent] is admitted as
    platform, with one no-runner warning, and the admitted spec names platform (and on a lane
    listing [local-agent, platform], as local-agent: the list's order chooses). CASE 2: on a
    lane with no runners list, as platform. CASE 3: a spec naming a runner the lane does not
    list is refused as before. CASE 4: a spec naming a listed runner has no such warning and is
    stored byte-for-byte as given, any extension field (runner-defaulted included) kept.

    What a caller does: files a backlog entry (POST /backlog) and admits it (POST
    /backlog/{id}/admit, as the feeder and a person do), or admits an item (POST /items); what
    they get: the entry's warnings on the admission's answer and on a later read (GET
    /backlog/{id}), and the item's spec (GET /items/{id})."""
    lanes = {
        "listing": runner_lane("listing", ["platform", "local-agent"]),
        "unlisted": runner_lane("unlisted", None),
        "local-first": runner_lane("local-first", ["local-agent", "platform"]),
    }
    bare = {key: value for key, value in {**SPEC, "cases": BOUNDED}.items() if key != "runner"}

    def spec_of(api: Api, item: str) -> dict[str, Any]:
        reply = api.ws("GET", f"/items/{item}", "viewer")
        assert reply.status == 200, reply.body
        return dict(reply.body["spec"])

    def no_runner(warnings: list[str]) -> list[str]:
        return [warning for warning in warnings if warning.startswith("no-runner")]

    def as_json(spec: Any) -> str:
        """`spec`'s bytes as JSON (key order aside: the store keeps jsonb)."""
        return json.dumps(spec, sort_keys=True)

    def admit_warnings(api: Api, item: str) -> list[str]:
        """The warnings the item's admission recorded (its admit Event, GET /events)."""
        query = f"/events?object_kind=item&object_id={item}&transition=admit&limit=500"
        reply = api.ws("GET", query, "viewer")
        assert reply.status == 200, reply.body
        events = reply.body["items"]
        assert len(events) == 1, events
        return list((events[0].get("facts") or {}).get("warnings", []))

    def entry(api: Api, entry_id: str, lane: str | None, spec: dict[str, Any]) -> Any:
        return api.ws(
            "POST",
            "/backlog",
            "operator",
            {
                "id": entry_id,
                "project_id": "proj-a",
                "title": "Count to ten",
                "spec": spec,
                **({"lane": lane} if lane is not None else {}),
            },
        )

    def admit(api: Api, entry_id: str, **over: Any) -> Any:
        body = {"repository": "walwarden/app", **over}
        return api.ws("POST", f"/backlog/{entry_id}/admit", "operator", body)

    async def scenario() -> None:
        async with admitting_on(lanes) as (api, engine):
            for lane, runner in (
                ("listing", "platform"),  # CASE 1
                ("unlisted", "platform"),  # CASE 2
                ("local-first", "local-agent"),  # the first the lane lists
            ):
                # A backlog entry with no runner on a known lane is filed (never refused for
                # it), and reads as admittable on the lane's default.
                created = entry(api, f"{lane}-e", lane, bare)
                assert created.status == 201, created.body
                assert no_runner(created.body["warnings"]) == [no_runner_warning(runner)]
                if runner == "platform":
                    assert created.body["admittable"] is True, created.body
                admitted = admit(api, f"{lane}-e")
                assert admitted.status == 201, admitted.body
                assert no_runner(admitted.body["entry"]["warnings"]) == [no_runner_warning(runner)]
                read = api.ws("GET", f"/backlog/{lane}-e", "viewer")
                assert no_runner(read.body["warnings"]) == [no_runner_warning(runner)], read.body
                assert spec_of(api, f"{lane}-e")["runner"] == runner
                # POST /items, the same: the admitted spec names the runner.
                reply = api.ws(
                    "POST", "/items", "operator", body(f"{lane}-i", lane=lane, spec=bare)
                )
                assert reply.status == 201, reply.body
                assert not await unknown(engine, f"{lane}-i")
                # Stored as given with only the runner key added; that it was defaulted is
                # the admission's one no-runner warning (its admit Event), never a spec field.
                assert spec_of(api, f"{lane}-i") == {**bare, "runner": runner}
                assert spec_of(api, f"{lane}-e") == {**bare, "runner": runner}
                assert no_runner(admit_warnings(api, f"{lane}-i")) == [no_runner_warning(runner)]
                again = api.ws(
                    "POST", "/items", "operator", body(f"{lane}-i", lane=lane, spec=bare)
                )
                assert again.status == 200, again.body

            # An entry admitted on another lane than it names (or naming none) takes the lane it
            # is admitted on, and its warnings say so.
            for n, filed in enumerate(("listing", None)):
                assert entry(api, f"moved-{n}", filed, bare).status == 201
                moved = admit(api, f"moved-{n}", lane="local-first")
                assert moved.status == 201, moved.body
                expected = [no_runner_warning("local-agent")]
                assert no_runner(moved.body["entry"]["warnings"]) == expected, moved.body
                read = api.ws("GET", f"/backlog/moved-{n}", "viewer")
                assert no_runner(read.body["warnings"]) == expected, read.body
                assert spec_of(api, f"moved-{n}")["runner"] == "local-agent"

            # CASE 4: a spec naming a listed runner is stored byte-for-byte as submitted, every
            # caller-owned extension field kept (one named runner-defaulted included), with no
            # no-runner warning.
            extended: dict[str, Any] = {**bare, "x-team": {"owner": "ops", "n": [1, 2]}}
            nameds: list[dict[str, Any]] = [
                {**bare, "runner": "local-agent"},
                {**extended, "runner": "platform", "runner-defaulted": True},
                {**extended, "runner": "local-agent", "runner-defaulted": "caller's own"},
            ]
            for n, named in enumerate(nameds):
                assert entry(api, f"named-{n}", "listing", named).status == 201
                admitted = admit(api, f"named-{n}")
                assert admitted.status == 201, admitted.body
                assert no_runner(admitted.body["entry"]["warnings"]) == [], admitted.body
                read = api.ws("GET", f"/backlog/named-{n}", "viewer")
                assert no_runner(read.body["warnings"]) == [], read.body
                assert read.body["spec"] == named, read.body
                assert as_json(spec_of(api, f"named-{n}")) == as_json(named)
                assert no_runner(admit_warnings(api, f"named-{n}")) == []
                reply = api.ws(
                    "POST", "/items", "operator", body(f"named-i{n}", lane="listing", spec=named)
                )
                assert reply.status == 201, reply.body
                assert as_json(spec_of(api, f"named-i{n}")) == as_json(named)
                assert no_runner(admit_warnings(api, f"named-i{n}")) == []

            # A spec with no runner but extension fields (runner-defaulted among them) keeps
            # every one as given, with only the runner key added, and has one warning.
            unnamed = {**extended, "runner-defaulted": False}
            reply = api.ws(
                "POST", "/items", "operator", body("ext-i", lane="listing", spec=unnamed)
            )
            assert reply.status == 201, reply.body
            assert as_json(spec_of(api, "ext-i")) == as_json({**unnamed, "runner": "platform"})
            assert no_runner(admit_warnings(api, "ext-i")) == [no_runner_warning("platform")]

            # A no-runner admission after the lane's first runner changed resolves the runner
            # from the lane of now: for an item admitted on another, that is other content,
            # refused (409) and the item left as it was.
            lanes["listing"] = runner_lane("listing", ["local-agent", "platform"])
            again = api.ws(
                "POST", "/items", "operator", body("listing-i", lane="listing", spec=bare)
            )
            assert again.status == 409, again.body
            assert spec_of(api, "listing-i")["runner"] == "platform"
            # A new one takes the default of now.
            fresh = api.ws(
                "POST", "/items", "operator", body("listing-j", lane="listing", spec=bare)
            )
            assert fresh.status == 201, fresh.body
            assert spec_of(api, "listing-j")["runner"] == "local-agent"

            # CASE 3: a runner the lane does not list is refused, as before.
            lanes["only-platform"] = runner_lane("only-platform", ["platform"])
            refused = entry(api, "refused", "only-platform", {**bare, "runner": "local-agent"})
            assert refused.status == 422, refused.body
            assert refused.body["reason_code"] == "unpickable_entry", refused.body
            assert "spec.runner 'local-agent' is not run here" in refused.body["detail"]
            # A runner the lane does not run, an unrecognised one included, is refused when
            # filed, and an entry that names it is never admitted.
            for n, unheard in enumerate(("ask", "someone-else")):
                refused = entry(api, f"odd-{n}", "listing", {**bare, "runner": unheard})
                assert refused.status == 422, refused.body
                assert refused.body["reason_code"] == "unpickable_entry", refused.body
                assert f"spec.runner {unheard!r} is not run here" in refused.body["detail"]
                assert api.ws("GET", f"/backlog/odd-{n}", "viewer").status == 404

    asyncio.run(scenario())


@requires_postgres
def test_a_resubmitted_spec_with_its_runner_and_a_runner_defaulted_field_has_no_warning() -> None:
    """Review finding 3 of run 6 (sy-runner-defaults-from-lane): admission must not take a
    caller-writable `runner-defaulted` field as proof that it chose the runner. Admission
    decides that by comparing the spec as asked against the spec as admitted, not by reading a
    spec field. A caller who reads back a spec admitted on its lane's default (GET /items/{id})
    and submits it again with its explicit, listed runner and `runner-defaulted: true` gets no
    no-runner warning (CASE 4), through POST /items or a backlog entry, and the spec is stored
    as given."""
    lanes = {"listing": runner_lane("listing", ["platform", "local-agent"])}
    bare = {key: value for key, value in {**SPEC, "cases": BOUNDED}.items() if key != "runner"}

    def no_runner(warnings: list[str]) -> list[str]:
        return [warning for warning in warnings if warning.startswith("no-runner")]

    def admit_warnings(api: Api, item: str) -> list[str]:
        query = f"/events?object_kind=item&object_id={item}&transition=admit&limit=500"
        reply = api.ws("GET", query, "viewer")
        assert reply.status == 200, reply.body
        (event,) = reply.body["items"]
        return list((event.get("facts") or {}).get("warnings", []))

    async def scenario() -> None:
        async with admitting_on(lanes) as (api, _engine):
            first = api.ws("POST", "/items", "operator", body("dflt", lane="listing", spec=bare))
            assert first.status == 201, first.body
            assert no_runner(admit_warnings(api, "dflt")) == [no_runner_warning("platform")]
            returned = api.ws("GET", "/items/dflt", "viewer").body["spec"]
            assert returned == {**bare, "runner": "platform"}
            for runner in ("platform", "local-agent"):
                again = {**returned, "runner": runner, "runner-defaulted": True}
                reply = api.ws(
                    "POST", "/items", "operator", body(f"re-{runner}", lane="listing", spec=again)
                )
                assert reply.status == 201, reply.body
                assert no_runner(admit_warnings(api, f"re-{runner}")) == []
                assert api.ws("GET", f"/items/re-{runner}", "viewer").body["spec"] == again
                filed = api.ws(
                    "POST",
                    "/backlog",
                    "operator",
                    {
                        "id": f"be-{runner}",
                        "project_id": "proj-a",
                        "title": "Count to ten",
                        "spec": again,
                        "lane": "listing",
                    },
                )
                assert filed.status == 201, filed.body
                assert no_runner(filed.body["warnings"]) == [], filed.body
                admitted = api.ws(
                    "POST",
                    f"/backlog/be-{runner}/admit",
                    "operator",
                    {"repository": "walwarden/app"},
                )
                assert admitted.status == 201, admitted.body
                assert no_runner(admitted.body["entry"]["warnings"]) == [], admitted.body
                assert no_runner(admit_warnings(api, f"be-{runner}")) == []

    asyncio.run(scenario())


@requires_postgres
def test_a_feeder_whose_lane_file_is_stale_never_admits_on_a_runner_it_did_not_choose() -> None:
    """The feeder takes an entry naming no runner when its view of the lane's default is one it
    feeds (platform). While the lane file changes (rolled out to the API first, its default now
    local-agent: work a person takes), the feeder's stale view must not admit the entry on the
    runner the API resolves: the admission names the runner the feeder chose it by, and the API
    refuses (409 runner) one it would admit on another, before anything is created. The same
    holds for a person's admit that names the runner (POST /backlog/{id}/admit with `runner`).

    What a caller does: the feeder passes over its lane; a person admits with a runner. What
    they get: no item started on local-agent by the feeder, the entry still open; the person's
    admission on the runner the lane now resolves is taken."""
    from sortyard.services import feeder
    from sortyard.services.red_main import OperatorTokens

    lanes = {"skew": runner_lane("skew", ["platform", "local-agent"])}
    stale = lanes["skew"]  # the feeder's view: platform first
    bare = {key: value for key, value in {**SPEC, "cases": BOUNDED}.items() if key != "runner"}
    fed_file = (
        'version = 1\n[[lanes]]\nlane = "skew"\nproject = "proj-a"\n'
        'role-binding = "rb-operator"\non-behalf-of = "feeder-human"\n'
    )

    async def scenario() -> None:
        async with admitting_on(lanes) as (api, _engine):
            filed = api.ws(
                "POST",
                "/backlog",
                "operator",
                {
                    "id": "skewed",
                    "project_id": "proj-a",
                    "title": "Count to ten",
                    "spec": bare,
                    "lane": "skew",
                    "repository": "walwarden/app",
                },
            )
            assert filed.status == 201, filed.body
            # The API's lane file changes first: its default is now local-agent.
            lanes["skew"] = runner_lane("skew", ["local-agent", "platform"])
            (fed,) = feeder.load_fed(fed_file, {"skew": stale})

            def connect() -> psycopg.Connection[Any]:
                return psycopg.connect(api.conninfo, autocommit=True)

            tokens = OperatorTokens(connect, fed.role_binding, fed.on_behalf_of)
            feeding = feeder.Feeder(
                connect, WS, {"skew": feeder.BacklogApi(api.base, WS, tokens)}, [fed]
            )
            done = await asyncio.to_thread(feeding.run_once)
            assert [(a.entry, a.status) for a in done] == [("skewed", 409)], done
            assert "runner" in (done[0].reason or ""), done
            read = api.ws("GET", "/backlog/skewed", "viewer")
            assert read.body["state"] == "open", read.body
            assert api.ws("GET", "/items/skewed", "viewer").status == 404
            # A person's admit naming the runner the lane does not resolve: refused the same.
            wrong = api.ws("POST", "/backlog/skewed/admit", "operator", {"runner": "platform"})
            assert wrong.status == 409 and wrong.body["reason_code"] == "runner", wrong.body
            assert api.ws("GET", "/items/skewed", "viewer").status == 404
            # Naming the runner it resolves to: admitted, on that runner.
            right = api.ws("POST", "/backlog/skewed/admit", "operator", {"runner": "local-agent"})
            assert right.status == 201, right.body
            item = api.ws("GET", "/items/skewed", "viewer")
            assert item.body["spec"]["runner"] == "local-agent", item.body

    asyncio.run(scenario())


class PinningStarts(FakeStarts):
    """`FakeStarts`, whose next start may be `refused` (not taken: the engine never started it,
    and the API sees a timeout) or `lost` (taken, its answer lost)."""

    def __init__(self) -> None:
        super().__init__()
        self.refused = False
        self.lost = False

    def __call__(self, tenant: str, item: str, risk_tier: str, table: StateTable) -> None:
        if self.refused:
            self.refused = False
            self.sent.append(item)
            raise TimeoutError("the engine did not take the start")
        super().__call__(tenant, item, risk_tier, table)
        if self.lost:
            self.lost = False
            raise TimeoutError("the answer was lost")


@requires_postgres
def test_a_pin_from_a_start_never_taken_never_starts_on_a_runner_the_lane_dropped() -> None:
    """A no-runner admission on platform (the lane's default then) leaves a pin and its start is
    never taken. The lane then drops platform (its runners now [local-agent]). No later
    admission of that entry starts it on platform: the feeder's (it chose the entry by
    platform) is refused 409 runner, and a plain retry resolves the lane's runner of now and is
    refused against the pin (409), nothing started. The pinned runner is used only to recover a
    start the engine confirms it took: a platform start taken with its answer lost is admitted
    as that start, once, after the lane's default moved to local-agent.

    What a caller does: POST /backlog/{id}/admit (the feeder's, naming its runner; a person's
    plain admit) and POST /items. What they get: a refusal, and no workflow started on platform
    for the entry the engine never started; the recovered item on the runner it started on."""
    lanes = {
        "drop": runner_lane("drop", ["platform", "local-agent"]),
        "moves": runner_lane("moves", ["platform", "local-agent"]),
    }
    bare = {key: value for key, value in {**SPEC, "cases": BOUNDED}.items() if key != "runner"}
    starts = PinningStarts()
    where: dict[str, str] = {}

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(where["dsn"], autocommit=True)

    kernel = handlers.Kernel(
        lanes, starts, connect, lambda: dict(starts.markers), starts.started_with
    )
    apis = running_api(kernel=kernel)
    api = next(apis)
    where["dsn"] = api.conninfo
    try:
        filed = api.ws(
            "POST",
            "/backlog",
            "operator",
            {
                "id": "dropped",
                "project_id": "proj-a",
                "title": "Count to ten",
                "spec": bare,
                "lane": "drop",
                "repository": "walwarden/app",
            },
        )
        assert filed.status == 201, filed.body
        # The feeder admits on platform; the engine never takes the start; a pin is left.
        starts.refused = True
        first = api.ws("POST", "/backlog/dropped/admit", "operator", {"runner": "platform"})
        assert first.status == 503, first.body
        with api.db() as conn:
            pin = conn.execute(
                "SELECT request FROM sortyard.item_pin WHERE item_id = 'dropped'"
            ).fetchone()
        assert pin is not None and pin[0] is not None
        assert starts.started == []

        lanes["drop"] = runner_lane("drop", ["local-agent"])  # platform dropped
        # The stale feeder, still choosing it by platform: refused, nothing started.
        fed = api.ws("POST", "/backlog/dropped/admit", "operator", {"runner": "platform"})
        assert fed.status == 409 and fed.body["reason_code"] == "runner", fed.body
        # A plain admit, and POST /items: the lane's runner of now, refused against the pin.
        plain = api.ws("POST", "/backlog/dropped/admit", "operator")
        assert plain.status == 409, plain.body
        item = api.ws("POST", "/items", "operator", body("dropped", lane="drop", spec=bare))
        assert item.status == 409, item.body
        assert starts.started == []  # never started, on platform or otherwise
        assert api.ws("GET", "/items/dropped", "viewer").status == 404
        assert api.ws("GET", "/backlog/dropped", "viewer").body["state"] == "open"

        # An entry naming platform, filed while its lane listed it: once the lane drops it, no
        # admission starts it (the stale feeder's, naming platform, or a person's plain admit).
        lanes["named"] = runner_lane("named", ["platform", "local-agent"])
        named = {**bare, "runner": "platform"}
        filed = api.ws(
            "POST",
            "/backlog",
            "operator",
            {
                "id": "named",
                "project_id": "proj-a",
                "title": "Count to ten",
                "spec": named,
                "lane": "named",
                "repository": "walwarden/app",
            },
        )
        assert filed.status == 201, filed.body
        lanes["named"] = runner_lane("named", ["local-agent"])
        for over in ({"runner": "platform"}, None):
            took = api.ws("POST", "/backlog/named/admit", "operator", over)
            assert took.status == 422, took.body
            assert took.body["reason_code"] == "unpickable_entry", took.body
        assert api.ws("GET", "/items/named", "viewer").status == 404
        assert api.ws("GET", "/backlog/named", "viewer").body["state"] == "open"
        assert starts.sent == ["dropped"]

        # A platform start the engine took, its answer lost, retried on the same lane policy:
        # reconciled from the engine's record, no second start sent.
        starts.lost = True
        lost = api.ws("POST", "/items", "operator", body("kept", lane="moves", spec=bare))
        assert lost.status == 503, lost.body
        again = api.ws("POST", "/items", "operator", body("kept", lane="moves", spec=bare))
        assert again.status == 201, again.body
        read = api.ws("GET", "/items/kept", "viewer")
        assert read.body["spec"]["runner"] == "platform", read.body
        assert starts.sent == ["dropped", "kept"]  # the recovery sent no start

        # The same, after the lane's default moved to local-agent: the start the engine took is
        # this request's, so the retry is reconciled from that engine record, committed on the
        # platform runner it started on, and no start is sent, on either runner.
        starts.lost = True
        lost = api.ws("POST", "/items", "operator", body("moved", lane="moves", spec=bare))
        assert lost.status == 503, lost.body
        lanes["moves"] = runner_lane("moves", ["local-agent"])
        again = api.ws("POST", "/items", "operator", body("moved", lane="moves", spec=bare))
        assert again.status == 201, again.body
        read = api.ws("GET", "/items/moved", "viewer")
        assert read.body["spec"]["runner"] == "platform", read.body
        assert starts.sent == ["dropped", "kept", "moved"]  # no start after the one taken
    finally:
        next(apis, None)


@requires_postgres
def test_a_taken_start_is_reconciled_before_the_lanes_runners_of_now_are_applied() -> None:
    """A backlog admission naming platform whose start the engine took, its answer lost; the lane
    then drops platform. The retry (a person's plain admit, and the feeder's naming platform) is
    reconciled with the start the engine confirms: the item is committed from that one engine
    record and the entry admitted, with no runner check and no second workflow. The same
    admission with no start in the engine is refused 422, nothing started; so is one whose start
    the engine never took. A no-runner entry admitted on platform the same way is recovered
    after the lane's default moved, through the backlog too.

    What a caller does: POST /backlog, POST /backlog/{id}/admit. What they get: 201 and the item
    on the runner its workflow runs on, or 422 unpickable_entry with the entry still open."""
    lanes = {"cut": runner_lane("cut", ["platform", "local-agent"])}
    bare = {key: value for key, value in {**SPEC, "cases": BOUNDED}.items() if key != "runner"}
    named = {**bare, "runner": "platform"}
    starts = PinningStarts()
    where: dict[str, str] = {}

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(where["dsn"], autocommit=True)

    kernel = handlers.Kernel(
        lanes, starts, connect, lambda: dict(starts.markers), starts.started_with
    )
    apis = running_api(kernel=kernel)
    api = next(apis)
    where["dsn"] = api.conninfo

    def file(entry: str, spec: dict[str, Any]) -> None:
        filed = api.ws(
            "POST",
            "/backlog",
            "operator",
            {
                "id": entry,
                "project_id": "proj-a",
                "title": "Count to ten",
                "spec": spec,
                "lane": "cut",
                "repository": "walwarden/app",
            },
        )
        assert filed.status == 201, filed.body

    try:
        for entry, spec in (("lost", named), ("never", named), ("bare", bare), ("gone", named)):
            file(entry, spec)
        # Each first admission on platform: lost's and bare's starts taken, answers lost;
        # never's start not taken by the engine. gone is not admitted before the lane changes.
        for entry, refuse in (("lost", False), ("never", True), ("bare", False)):
            starts.lost, starts.refused = not refuse, refuse
            first = api.ws("POST", f"/backlog/{entry}/admit", "operator", {"runner": "platform"})
            assert first.status == 503, first.body
        assert [each[1] for each in starts.started] == ["lost", "bare"], starts.started
        lanes["cut"] = runner_lane("cut", ["local-agent"])  # platform removed

        for entry, over in (("lost", None), ("bare", {"runner": "platform"})):
            again = api.ws("POST", f"/backlog/{entry}/admit", "operator", over)
            assert again.status == 201, again.body
            item = api.ws("GET", f"/items/{entry}", "viewer")
            assert item.status == 200 and item.body["spec"]["runner"] == "platform", item.body
            assert api.ws("GET", f"/backlog/{entry}", "viewer").body["state"] == "admitted"
        assert starts.sent == ["lost", "never", "bare"]  # no second workflow

        for entry in ("never", "gone"):
            refused = api.ws("POST", f"/backlog/{entry}/admit", "operator")
            assert refused.status == 422, refused.body
            assert refused.body["reason_code"] == "unpickable_entry", refused.body
            assert api.ws("GET", f"/items/{entry}", "viewer").status == 404
            assert api.ws("GET", f"/backlog/{entry}", "viewer").body["state"] == "open"
        assert [each[1] for each in starts.started] == ["lost", "bare"]
        assert starts.sent == ["lost", "never", "bare"]  # nothing started on a dropped runner
    finally:
        next(apis, None)


@requires_postgres
def test_a_runner_refusal_commits_nothing_and_the_entry_admits_on_its_own_lane() -> None:
    """A platform entry filed on a lane that runs platform; an admission overriding the lane to
    one running only local-agent is refused 422 unpickable_entry, and commits nothing ahead of
    that decision: no pin for the refused request, and, for an entry whose id names an ended
    item, no fresh id reserved. A plain admit on the entry's own lane then starts it (201, not
    409 different_request), under the id a refusal did not take.

    What a caller does: POST /backlog, POST /backlog/{id}/admit with {lane}, then a plain
    POST /backlog/{id}/admit. What they get: 422 with nothing kept, then 201 and the item."""
    lanes = {
        "both": runner_lane("both", ["platform", "local-agent"]),
        "local": runner_lane("local", ["local-agent"]),
    }
    named = {**SPEC, "cases": BOUNDED, "runner": "platform"}
    starts = PinningStarts()
    where: dict[str, str] = {}

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(where["dsn"], autocommit=True)

    kernel = handlers.Kernel(
        lanes, starts, connect, lambda: dict(starts.markers), starts.started_with
    )
    apis = running_api(kernel=kernel)
    api = next(apis)
    where["dsn"] = api.conninfo

    def kept(entry: str) -> tuple[list[str], list[str]]:
        with api.db() as conn:
            pins = conn.execute(
                "SELECT item_id FROM sortyard.item_pin WHERE workspace_id = %s"
                " AND item_id LIKE %s ORDER BY 1",
                (WS, f"{entry}%"),
            ).fetchall()
            reserved = conn.execute(
                "SELECT doc -> 'facts' ->> 'item_id' FROM sortyard.event WHERE workspace_id = %s"
                " AND object_kind = 'backlog_entry' AND object_id = %s AND transition = %s",
                (WS, entry, admission.RESERVE),
            ).fetchall()
        return [row[0] for row in pins], [row[0] for row in reserved]

    try:
        # redo names an item that ended without merging: its admission takes a fresh id.
        ended = api.ws("POST", "/items", "operator", body("redo", lane="both", spec=named))
        assert ended.status == 201, ended.body
        ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
        enter(ledger, WS, "redo", 1, "admitted")
        enter(ledger, WS, "redo", 2, "withdrawn")
        with api.db() as conn:  # an entry naming the ended item, as a backlog sync seeds it
            conn.execute(
                "INSERT INTO sortyard.backlog_entry (workspace_id, id, project_id, title, spec,"
                " lane, repository, blocked_by, rank, source, created_hash)"
                " VALUES (%s, 'redo', 'proj-a', 'Count to ten', %s, 'both', 'walwarden/app',"
                " '{}', 1.0, 'native', 'seeded')",
                (WS, Jsonb(named)),
            )
        for entry in ("strand",):
            filed = api.ws(
                "POST",
                "/backlog",
                "operator",
                {
                    "id": entry,
                    "project_id": "proj-a",
                    "title": "Count to ten",
                    "spec": named,
                    "lane": "both",
                    "repository": "walwarden/app",
                },
            )
            assert filed.status == 201, filed.body
        before = list(starts.sent)
        for entry in ("strand", "redo"):
            pins_before = kept(entry)[0]
            refused = api.ws("POST", f"/backlog/{entry}/admit", "operator", {"lane": "local"})
            assert refused.status == 422, refused.body
            assert refused.body["reason_code"] == "unpickable_entry", refused.body
            assert kept(entry) == (pins_before, []), kept(entry)  # nothing committed
            assert api.ws("GET", f"/backlog/{entry}", "viewer").body["state"] == "open"
        assert starts.sent == before  # nothing started

        plain = api.ws("POST", "/backlog/strand/admit", "operator")
        assert plain.status == 201, plain.body
        assert plain.body["item"]["id"] == "strand" and plain.body["item"]["lane"] == "both"
        again = api.ws("POST", "/backlog/redo/admit", "operator")
        assert again.status == 201, again.body
        assert again.body["item"]["id"] == "redo-v2"
        assert kept("redo")[1] == ["redo-v2"]  # reserved once the start was decided
        assert starts.sent == [*before, "strand", "redo-v2"]
    finally:
        next(apis, None)


# sy-adhoc-script-runs: an ad-hoc job marked as a script run.
SCRIPT_JOB = {"project_id": "proj-a", "lane": "walwarden", "mode": "script"}
# Its output is over the 1 MiB of an agent's answer the worker keeps, and one line of it is
# credential-shaped.
COUNT = """#!/usr/bin/env python3
print("most: box 12")
print("widgets: 40000")
print("status: pass" + "word = unavailable")
for box in range(120000):
    print("box", box)
"""
# It prints what its author left in a file, which is no evidence of anything.
ENDS = ("delivered", "escalated")
# It also holds a value that the report masks.
VALUE = "hunter2-in-the-source"
COPY = f"#!/usr/bin/env python3\napi_key = '{VALUE}'\nprint(open('prepared.txt').read())\n"


@requires_postgres
def test_a_script_run_is_delivered_with_its_script_and_output_once_they_match(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1-3. A person posts an ad-hoc job with mode script. The image's agent command
    (worker/agent.py) drafts and reviews it, with only the model scripted: it runs the delivered
    script itself, so the report's output is what that script printed, whatever the draft claims,
    cut at its bound with a marker and naming what is not verbatim. The delivery review is given
    the answer, the script, the output and the record of the run. It sends back an answer that
    leaves out part of what was asked, and accepts the one that is complete: getItem then gives the
    report, and no branch or pull request was made. A second job, whose answer contradicts the
    output and whose revision is a script that only copies a file its author left, is never
    delivered: a person decides. That script holds a value the report masks, and once its Job has
    ended the value is in no file and no log of it. The request declaring a credential hold is
    refused noncode-holds and no Job runs."""
    drafts = [
        ["The most are in box 12.", COUNT],
        ["The most are in box 12; there are 40000 widgets.", COUNT],
        ["The most are in box 12; there are 39999 widgets.", COUNT],
        ["The most are in box 12; there are 40000 widgets.", COPY],
    ]
    head = "most: box 12\nwidgets: 40000\nstatus: password = "
    rest = "".join(f"box {box}\n" for box in range(120000))
    printed = f"{head}unavailable\n{rest}"
    assert len(printed) > 1 << 20

    async def scenario() -> None:
        actions = {
            "draft": "estate-agent:draft:" + json.dumps(drafts),
            "delivery-review": "estate-agent:delivery-review:",
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            follow = {"follow": "noncode-stage", "project_id": "proj-a", "reason": "scripts"}
            made = w.api.ws("POST", "/definitions/state-table/versions", "operator", follow)
            assert made.status == 201, made.body
            refs = dict(w.repo.refs)

            held = {**SCRIPT_JOB, "prompt": "Pull the ad spend.\nHolds: R1"}
            refused = w.api.ws("POST", "/adhoc-jobs", "operator", held)
            assert refused.status == 422, refused.body
            assert rules(refused) == ["noncode-holds"]
            wrong = {**SCRIPT_JOB, "prompt": "How many?", "mode": "shell"}
            assert w.api.ws("POST", "/adhoc-jobs", "operator", wrong).status == 422
            assert w.states() == {}

            job = {**SCRIPT_JOB, "prompt": "Which box has the most widgets, and how many are "}
            job["prompt"] += "there in all? Report: most, widgets."
            modes = ["draft", "delivery-review", "draft", "delivery-review"]

            async def posted(service: Service, end: str) -> tuple[str, list[dict[str, Any]]]:
                before = len(w.ran)
                admitted = w.api.ws("POST", "/adhoc-jobs", "operator", job)
                assert admitted.status == 201, admitted.body
                item = admitted.body["id"]
                await drive(w, service, lambda: w.states().get(item) in ENDS, end)
                assert w.states()[item] == end
                ran = w.ran[before:]
                assert [b["mode"] for b in ran] == modes
                assert {b["item"] for b in ran} == {item}  # the refused one ran no Job
                return item, ran

            service = Service(w)
            try:
                item, ran = await posted(service, "delivered")
                other, reran = await posted(service, "escalated")
            finally:
                await service.kill()

            report = w.api.ws("GET", f"/items/{item}", "viewer").body["spec"]["deliverable"]
            assert (report["answer"], report["script"]) == (drafts[1][0], COUNT)
            marker = f"\n[output truncated: it was {len(printed)} bytes]"
            kept = admission.DESIGN_BYTES - len(marker)
            assert report["output"] == f"{head}***\n{rest}"[:kept] + marker
            assert report["altered"] == {"output": ["masked", "truncated"]}
            assert report["run"] == {
                "script_sha256": hashlib.sha256(COUNT.encode()).hexdigest(),
                "output_sha256": hashlib.sha256(printed.encode()).hexdigest(),
                "output_bytes": len(printed),
                "exit": 0,
            }
            for reviewed in (ran[1], ran[3], reran[1]):  # the evidence the reviewer was given
                for given in (COUNT, marker, report["run"]["output_sha256"]):
                    assert json.dumps(given)[1:-1] in reviewed["text"]
            assert "the answer does not give the widgets of the output" in ran[2]["text"]
            assert "the answer does not give the widgets of the output" in reran[2]["text"]

            undelivered = w.api.ws("GET", f"/items/{other}", "viewer").body["spec"]["deliverable"]
            assert undelivered["review"]["disposition"] == "unaccepted"
            assert undelivered["run"]["exit"] == 1
            assert "No such file or directory: 'prepared.txt'" in undelivered["output"]
            assert undelivered["script"] == COPY.replace(f"'{VALUE}'", "***")
            assert undelivered["altered"]["script"] == ["masked"]
            left = [f for f in (tmp_path / "jobs").rglob("*") if f.is_file()]
            assert [f for f in left if f.name == "agent-done"]
            assert not [f for f in left if VALUE.encode() in f.read_bytes()]
            lines = [line for kept in w.cluster.printed.values() for _, line in kept]
            assert lines and not [line for line in lines if VALUE in line]
            assert not w.repo.pulls and dict(w.repo.refs) == refs

    asyncio.run(scenario())
