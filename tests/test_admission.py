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
import os
import pathlib
import shutil
import subprocess
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import psycopg.conninfo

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
from tests.api_harness import ITEM, OTHER_WS, WS, Api, project, running_api
from tests.kernel_harness import SILENT, Owners, until
from tests.pg import requires_postgres
from tests.runtime_harness import LANE as LANE_TEXT
from tests.verify_table import verify_table
from tests.worker_harness import LANE

SPEC = {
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
        "no-acceptance-test": {"spec": {"outcome": "it works", "acceptance": []}},
        "unresolved-link": {"blocked_by": ["NO-SUCH-ITEM"]},
    }
    more: list[tuple[str, dict[str, Any]]] = [
        ("no-acceptance-test", {"spec": {"outcome": "it works"}}),
        # A test with no name is not a named acceptance test.
        ("no-acceptance-test", {"spec": {**SPEC, "acceptance": [{"test": "tests/test_x.py"}]}}),
        ("no-outcome", {"spec": {"acceptance": SPEC["acceptance"]}}),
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
                "no-outcome",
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
def test_admission_refuses_a_spec_whose_feasibility_names_what_does_not_exist() -> None:
    """admission refuses a spec whose feasibility list names a nonexistent operation or schema
    field (reason infeasible-ref, and no item/spec/link row is written), admits a spec whose
    feasibility refs all resolve or are marked adds, and admits a spec with no feasibility key
    with every existing message unchanged

    A caller files items over POST /items. References resolve against permissions.OPERATIONS
    (`op:`) and the packaged models/schemas.json (`field:`); an `adds:` one is never checked;
    a malformed `feasibility` is itself a reason (`bad-feasibility`); every reason is given
    together with the others, not only the first."""
    feasible = [
        "op:admitItem",
        "op:getSession",
        "field:Task.body",
        "field:ThroughputWindow.window_start",
        "adds: the field this item introduces",
        "adds:op:getThroughputBars",
    ]
    nowhere = "op:getThroughputBars"
    no_field = "field:ThroughputWindow.bars"

    async def scenario() -> None:
        async with admitting() as (api, engine):
            before = rows(api)
            # A reference that resolves to nothing is refused, with its exact reason.
            # Nothing is trimmed: a reference is matched exactly as declared, and named in the
            # reason as it was submitted.
            for ref in (
                nowhere,
                no_field,
                "field:NoSuchSchema.body",
                "field:Task",
                "op: admitItem",
                "op:admitItem ",
                "field: Task.body",
                "field:Task.body ",
            ):
                spec = {**SPEC, "feasibility": [*feasible, ref]}
                reply = api.ws("POST", "/items", "operator", body(spec=spec))
                assert rules(reply) == ["infeasible-ref"], ref
                assert reply.body["reasons"] == [
                    f"infeasible-ref: {ref} is not an operation in permissions.OPERATIONS"
                    " or a field in models/schemas.json"
                ]
            # A feasibility that is not a list of references is refused too.
            malformed: list[Any] = [
                "op:admitItem",
                [{"op": "a"}],
                ["admitItem"],
                ["op:"],
                [3],
                [" op:admitItem"],
                ["field :Task.body"],
                [{"kind": " op", "ref": "admitItem"}],
            ]
            for bad in malformed:
                spec = {**SPEC, "feasibility": bad}
                reply = api.ws("POST", "/items", "operator", body(spec=spec))
                assert rules(reply) == ["bad-feasibility"], bad
            # Every reason at once, alongside the spec's other failures.
            spec = {"notes": "no outcome", "feasibility": [nowhere, no_field, "?"]}
            reply = api.ws("POST", "/items", "operator", body(spec=spec, blocked_by=["NOPE"]))
            assert rules(reply) == [
                "bad-feasibility",
                "infeasible-ref",
                "infeasible-ref",
                "no-acceptance-test",
                "no-outcome",
                "unresolved-link",
            ]
            # Refused: no item, item_spec or item_link row, and no workflow.
            assert rows(api) == before and await unknown(engine, "ITEM-1")
            # Every reference resolves or is marked adds: admitted, its spec stored unchanged.
            spec = {**SPEC, "feasibility": feasible}
            reply = api.ws("POST", "/items", "operator", body("FEAS-1", spec=spec))
            assert reply.status == 201, reply.body
            stored = Items(functools.partial(psycopg.connect, api.conninfo)).spec(WS, "FEAS-1")
            assert stored.spec == spec
            # No feasibility key: admitted as before, and its refusals read as before.
            reply = api.ws("POST", "/items", "operator", body("PLAIN-1", blocked_by=[ITEM]))
            assert reply.status == 201, reply.body
            plain = api.ws("POST", "/items", "operator", body("PLAIN-2", blocked_by=["NOPE"]))
            assert plain.body["reasons"] == [
                "unresolved-link: blocked_by 'NOPE' is not an item it can wait on"
            ]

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
def test_a_direct_caller_of_check_and_admit_resolves_against_the_shipped_catalogs() -> None:
    """A caller of the kernel's admission.check and admission.admit that gives no catalog has
    the spec's feasibility resolved against permissions.OPERATIONS and the packaged
    models/schemas.json, as an HTTP caller does: known references admit, unknown ones and ones
    padded with whitespace are refused as submitted, and a refused item writes no row."""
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
        before = rows(api)
        with psycopg.connect(api.conninfo) as conn:
            assert admission.check(conn, lanes, asked("DIRECT-1", known)) == []
            for ref in ("op:getThroughputBars", " op:admitItem", "field:Task.body "):
                reasons = admission.check(conn, lanes, asked("DIRECT-2", [*known, ref]))
                assert [r.split(":")[0] for r in reasons] == [
                    "bad-feasibility" if ref.startswith(" ") else "infeasible-ref"
                ], ref
                assert repr(ref) in reasons[0] or f" {ref} is not" in reasons[0], reasons
                try:
                    admission.admit(conn, lanes, asked("DIRECT-2", [*known, ref]))
                except admission.Refused as refused:
                    assert refused.reasons == reasons
                else:
                    raise AssertionError(f"{ref!r} was admitted")
        assert rows(api) == before
        with psycopg.connect(api.conninfo) as conn:
            assert admission.admit(conn, lanes, asked("DIRECT-1", known)) is True
        stored = Items(functools.partial(psycopg.connect, api.conninfo)).spec(WS, "DIRECT-1")
        assert stored.spec["feasibility"] == known


NO_NAMED_CASES = (
    "no-named-cases: a platform spec must name its cases; an open-ended spec (a guard with no"
    " finite list of cases, like D2) is refused"
)
NO_OUT_OF_SCOPE = (
    "no-out-of-scope: a platform spec must state what it will not do (an OUT OF SCOPE entry)"
)
BOUNDED = [
    "CASE 1. The widget counts to ten.",
    "OUT OF SCOPE (not findings of this item): counting past ten.",
]


@requires_postgres
def test_admission_refuses_a_platform_spec_without_named_cases_or_an_out_of_scope_entry() -> None:
    """admission refuses a runner:platform spec that names no cases (no-named-cases) and one
    that names cases but no out-of-scope entry (no-out-of-scope), writing no row, and admits a
    platform spec that has both

    A caller files items over POST /items."""

    async def scenario() -> None:
        async with admitting() as (api, engine):
            before = rows(api)
            # No named case: cases missing, not a list, empty, or with no CASE-marked entry.
            for cases in (None, "CASE 1. one", [], ["the widget counts", BOUNDED[1]], [7]):
                spec: dict[str, Any] = {**SPEC, "runner": "platform"}
                if cases is not None:
                    spec["cases"] = cases
                reply = api.ws("POST", "/items", "operator", body(spec=spec))
                assert reply.status == 422, cases
                assert NO_NAMED_CASES in reply.body["reasons"], cases
                assert rules(reply)[0] == "no-named-cases", cases
            # Named cases, but nothing out of scope.
            spec = {**SPEC, "runner": "platform", "cases": BOUNDED[:1]}
            reply = api.ws("POST", "/items", "operator", body(spec=spec))
            assert reply.body["reasons"] == [NO_OUT_OF_SCOPE]
            # Refused: no item, item_spec or item_link row, and no workflow.
            assert rows(api) == before and await unknown(engine, "ITEM-1")
            # Both: admitted, its spec stored unchanged.
            spec = {**SPEC, "runner": "platform", "cases": BOUNDED}
            reply = api.ws("POST", "/items", "operator", body("PLAT-1", spec=spec))
            assert reply.status == 201, reply.body
            stored = Items(functools.partial(psycopg.connect, api.conninfo)).spec(WS, "PLAT-1")
            assert stored.spec == spec

    asyncio.run(scenario())


@requires_postgres
def test_a_spec_not_for_the_platform_runner_admits_unchanged_and_reasons_come_together() -> None:
    """a spec that is not runner:platform admits unchanged and every existing admission test
    passes, and consistency reasons are returned together with all other reasons rather than
    only the first"""

    async def scenario() -> None:
        async with admitting() as (api, _engine):
            # Another runner, or none: no cases asked of it.
            for item, extra in (("LOCAL-1", {"runner": "local"}), ("NONE-1", {})):
                spec = {**SPEC, **extra}
                reply = api.ws("POST", "/items", "operator", body(item, spec=spec))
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
            assert rules(reply) == [
                "infeasible-ref",
                "no-acceptance-test",
                "no-named-cases",
                "no-out-of-scope",
                "no-outcome",
                "unresolved-link",
            ]
            assert NO_NAMED_CASES in reply.body["reasons"]
            assert NO_OUT_OF_SCOPE in reply.body["reasons"]
            # Direct callers get the same reasons from the kernel.
            assert admission.consistency_reasons({"runner": "local"}) == []
            assert admission.consistency_reasons({"runner": "platform", "cases": BOUNDED}) == []

    asyncio.run(scenario())


NEEDS_LOCAL_AGENT = (
    "needs-local-agent: an item that holds a doctrine rule (R1-R10) must carry runner"
    " local-agent until the design workflow ships"
)


@requires_postgres
def test_admission_refuses_a_platform_spec_that_holds_a_doctrine_rule() -> None:
    """admission refuses a runner:platform spec whose holds names an R1-R10 rule with reason
    needs-local-agent and writes no row, admits a platform spec that holds no rule, and never
    refuses a non-platform spec for holding a rule

    A caller files items over POST /items."""

    async def scenario() -> None:
        async with admitting() as (api, engine):
            before = rows(api)
            platform = {**SPEC, "runner": "platform", "cases": BOUNDED}
            for holds in ("R2", ["R2", "R4"], "Holds: R2, R4", "R10", ["none", "R1"]):
                reply = api.ws(
                    "POST", "/items", "operator", body(spec={**platform, "holds": holds})
                )
                assert reply.status == 422, holds
                assert reply.body["reasons"] == [NEEDS_LOCAL_AGENT], holds
            # A leading `Holds:` line in the outcome declares the hold as well, with no
            # `holds` field or with one that names none.
            for outcome, declared in (
                ("Holds: R2, R4\nthe widget counts to ten", None),
                ("the widget counts to ten\nHolds: R10 - credential slots", None),
                ("holds: R3 and R7", "none"),
            ):
                spec = {**platform, "outcome": outcome}
                if declared is not None:
                    spec["holds"] = declared
                reply = api.ws("POST", "/items", "operator", body(spec=spec))
                assert reply.status == 422, outcome
                assert reply.body["reasons"] == [NEEDS_LOCAL_AGENT], outcome
            # Refused: no item, item_spec or item_link row, and no workflow.
            assert rows(api) == before and await unknown(engine, "ITEM-1")
            # A platform spec that holds no rule admits.
            # An identifier that only contains a rule's letters (R2D2, R10beta) is not one.
            free: tuple[Any, ...] = (
                None, "", [], "none", "Holds: none", "R11", ["X9"], "R2D2", ["R10beta"], "XR2",
            )  # fmt: skip
            for n, none in enumerate(free):
                spec = dict(platform) if none is None else {**platform, "holds": none}
                reply = api.ws("POST", "/items", "operator", body(f"FREE-{n}", spec=spec))
                assert reply.status == 201, (none, reply.body)
            # An outcome declaring no rule, or naming one only in prose, admits.
            for n, outcome in enumerate(
                (
                    "Holds: none - no R1-R10 rule held\nthe widget counts to ten",
                    "the widget counts to ten; it never touches R2 credentials",
                    "Holds: R2D2\nthe widget counts to ten",
                )
            ):
                spec = {**platform, "outcome": outcome}
                reply = api.ws("POST", "/items", "operator", body(f"PROSE-{n}", spec=spec))
                assert reply.status == 201, (outcome, reply.body)
            # One rule, failing closed: only an explicit local-agent runner may hold a rule, so
            # any other runner, a misspelt or differently cased platform runner, or none is
            # refused; local-agent (in any case or spacing) admits.
            others: tuple[dict[str, Any], ...] = (
                {"runner": "canary"}, {"runner": "filer"}, {}, {"runner": "Platform"},
                {"runner": " platform "}, {"runner": None}, {"runner": ["local-agent"]},
            )  # fmt: skip
            for n, extra in enumerate(others):
                spec = {**SPEC, **extra, "holds": ["R1", "R2", "R10"]}
                reply = api.ws("POST", "/items", "operator", body(f"OTHER-{n}", spec=spec))
                assert reply.status == 422, (extra, reply.body)
                assert NEEDS_LOCAL_AGENT in reply.body["reasons"], extra
            for n, runner in enumerate(("local-agent", "Local-Agent", " local-agent ")):
                spec = {**SPEC, "runner": runner, "holds": ["R1", "R2"], "outcome": "Holds: R2\nx"}
                reply = api.ws("POST", "/items", "operator", body(f"LOCAL-{n}", spec=spec))
                assert reply.status == 201, (runner, reply.body)

    asyncio.run(scenario())


@requires_postgres
def test_needs_local_agent_comes_together_with_every_other_reason() -> None:
    """the needs-local-agent reason is returned together with all other reasons and every
    existing admission test passes unchanged"""

    async def scenario() -> None:
        async with admitting() as (api, _engine):
            spec = {"runner": "platform", "holds": "Holds: R3", "feasibility": ["op:noSuchOp"]}
            reply = api.ws("POST", "/items", "operator", body(spec=spec, blocked_by=["NOPE"]))
            assert rules(reply) == [
                "infeasible-ref",
                "needs-local-agent",
                "no-acceptance-test",
                "no-named-cases",
                "no-out-of-scope",
                "no-outcome",
                "unresolved-link",
            ]
            assert NEEDS_LOCAL_AGENT in reply.body["reasons"]
            # Direct callers get the same reason from the kernel.
            assert admission.routing_reasons({"runner": "platform", "holds": "R5"}) == [
                NEEDS_LOCAL_AGENT
            ]
            assert admission.routing_reasons({"runner": "local-agent", "holds": "R5"}) == []

    asyncio.run(scenario())


def test_a_hold_is_read_in_every_shape_it_can_be_declared() -> None:
    """a doctrine hold is found however the spec declares it: nested in holds, as a mapping, in
    a Markdown-formatted Holds line, or in a Holds line inside cases or any other text field; a
    rule only mentioned in prose, or "Holds: none", declares none"""
    held = (
        {"holds": {"rules": ["R2"]}},
        {"holds": {"R4": "credential slots"}},
        {"holds": [["R7"]]},
        {"outcome": "- **Holds:** R2, R4\nthe widget"},
        {"outcome": "> Holds: R9"},
        {"outcome": "## Holds: R10"},
        {"cases": ["CASE 1. the widget", "Holds: R3"]},
        {"notes": {"why": "Holds: R5"}},
    )
    for extra in held:
        spec = {"runner": "platform", **extra}
        assert admission.routing_reasons(spec) == [NEEDS_LOCAL_AGENT], extra
        assert admission.routing_reasons({**spec, "runner": "local-agent"}) == [], extra
    free = (
        {"outcome": "it never touches R2 credentials"},
        {"outcome": "Holds: none - no R1-R10 rule held"},
        {"cases": ["CASE 1. see R2 for context"]},
        {"holds": {"rule": "R11"}},
    )
    for extra in free:
        assert admission.routing_reasons({"runner": "platform", **extra}) == [], extra
