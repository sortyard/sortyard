"""Acceptance (SY-V3-LEDGER-AND-VIEW): the tracker reads the projection, and a change goes to
the workflow as a signal.

The API service, the database, the ledger, the item workflow and the engine (its test server)
are all real. The request test sends an HTTP request to the service, which signals the real
workflow through the engine; only the owners and the decision service are fakes.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import itertools
import json
import pathlib
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers, permissions
from sortyard.engine import Engine, Registry
from sortyard.engine.blocking import BlockingEngine
from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel.item import register, start_item
from sortyard.kernel.ledger import Ledger
from tests.api_harness import ITEM, OTHER_WS, WS, Api, running_api
from tests.kernel_harness import DEADLINE, SILENT, Owners, until
from tests.pg import requires_postgres
from tests.verify_table import verify_table

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "sortyard"


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def books(api: Api) -> Ledger:
    return Ledger(functools.partial(psycopg.connect, api.conninfo))


def enter(ledger: Ledger, item: str, sequence: int, state: str, entered: datetime) -> None:
    """Record that `item` entered `state` at `entered`, as its workflow would."""
    declared = verify_table().state(state)
    ledger.record(
        {
            "item": item,
            "tenant": WS,
            "sequence": sequence,
            "state": state,
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": entered.isoformat(),
            "from_state": None if sequence == 1 else "admitted",
            "from_kind": None if sequence == 1 else "queue",
            "cause": "start" if sequence == 1 else "outcome",
        }
    )


@requires_postgres
def test_the_project_queue_lists_items_in_link_order_with_state_owner_and_age(api: Api) -> None:
    """The project queue lists items in link order with state, owner and age."""
    ledger = books(api)
    # Created in this order (after the harness's own unstarted item-1); the links say
    # otherwise: C waits on B, B waits on A. D and item-1 have no links.
    for item, milestone in (
        ("C", "ms-2"),
        ("B", "ms-1"),
        ("A", "ms-1"),
        ("D", None),
        ("DONE", None),
    ):
        ledger.create_item(
            tenant=WS, item=item, project="proj-a", title=f"Item {item}", milestone=milestone
        )
    ledger.create_item(tenant=WS, item="ELSEWHERE", project="proj-b", title="Another project")
    ledger.create_item(tenant=OTHER_WS, item="THEIRS", project="proj-a", title="Another tenant")
    ledger.link(tenant=WS, item="C", blocked_by="B")
    ledger.link(tenant=WS, item="B", blocked_by="A")
    ledger.link(tenant=WS, item="A", blocked_by="DONE")  # a blocker that is done holds nothing
    now = datetime.now(UTC)
    enter(ledger, "A", 1, "admitted", now - timedelta(hours=3))
    enter(ledger, "A", 2, "building", now - timedelta(hours=1))
    enter(ledger, "B", 1, "admitted", now - timedelta(minutes=30))
    enter(ledger, "DONE", 1, "admitted", now - timedelta(days=2))
    enter(ledger, "DONE", 2, "merged", now - timedelta(days=1))

    reply = api.ws("GET", "/projects/proj-a/queue", "viewer")
    assert reply.status == 200, reply.body
    queue = reply.body["items"]
    # Link order: A before B before C. The unlinked items keep their creation order around
    # them; the merged item, the other project's and the other tenant's are not listed.
    assert [row["id"] for row in queue] == [ITEM, "A", "D", "B", "C"]
    by_id = {row["id"]: row for row in queue}
    assert (by_id["A"]["state"], by_id["A"]["owner"], by_id["A"]["reason"]) == (
        "building",
        "executor",
        "build-in-progress",
    )
    assert by_id["A"]["limit"] == "by risk tier: low 30m, medium 1h, high 2h"
    assert (by_id["B"]["state"], by_id["B"]["owner"], by_id["B"]["limit"]) == (
        "admitted",
        "scheduler",
        "none",
    )
    assert (by_id["C"]["state"], by_id["C"]["owner"]) == (None, None)
    assert [by_id[item]["blocked_by"] for item in ("A", "B", "C", "D")] == [[], ["A"], ["B"], []]
    assert [by_id[item]["milestone_id"] for item in ("A", "B", "C", "D")] == [
        "ms-1",
        "ms-1",
        "ms-2",
        None,
    ]
    # Age: the time in the state, to the second the database read it. A is an hour into
    # building, B half an hour into the queue (its limit is none; its age is what is reported).
    assert 3600 <= by_id["A"]["age_seconds"] < 3600 + DEADLINE
    assert 1800 <= by_id["B"]["age_seconds"] < 1800 + DEADLINE
    assert 0 <= by_id["C"]["age_seconds"] < DEADLINE  # not started: since it was created

    # A project-confined agent reads its own project's queue and no other.
    assert api.ws("GET", "/projects/proj-a/queue", "grooming-agent").status == 200
    assert api.ws("GET", "/projects/proj-b/queue", "grooming-agent").status == 403
    assert [
        row["id"] for row in api.ws("GET", "/projects/proj-b/queue", "admin").body["items"]
    ] == ["ELSEWHERE"]

    # The projects with their items counted by state kind; unstarted items count as queue.
    projects = api.ws("GET", "/item-projects", "viewer")
    assert projects.status == 200, projects.body
    counts = {row["project_id"]: row["counts"] for row in projects.body["items"]}
    assert [row["project_id"] for row in projects.body["items"]] == sorted(counts)
    assert counts["proj-a"]["work"] == 1 and counts["proj-a"]["terminal"] == 1
    # item-1, A, B, C, D, DONE; not proj-b or the other tenant's
    assert sum(counts["proj-a"].values()) == 6
    assert counts["proj-b"]["queue"] == 1
    confined = api.ws("GET", "/item-projects", "grooming-agent")
    assert [row["project_id"] for row in confined.body["items"]] == ["proj-a"]

    # The timeline of one item: its events in ledger order.
    timeline = api.ws("GET", "/items/A/timeline", "viewer")
    assert timeline.status == 200, timeline.body
    assert [
        (e["transition"]["from"], e["transition"]["to"], e["facts"]["owner"])
        for e in timeline.body["items"]
    ] == [(None, "admitted", "scheduler"), ("admitted", "building", "executor")]
    assert api.ws("GET", "/items/THEIRS/timeline", "viewer").status == 404
    assert api.ws("GET", "/items/NO-SUCH/timeline", "viewer").status == 404


# Words that name a credential; no key of a recorded detail is one of them.
_CREDENTIAL = re.compile(r"token|secret|password|credential|api[_-]?key|bearer", re.IGNORECASE)


def keys(value: Any) -> Iterator[str]:
    """Every key of a JSON value, at any depth."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from keys(inner)


@requires_postgres
def test_an_items_runs_list_every_stay_in_order_with_owner_limit_dispatch_attempt_and_detail(
    api: Api,
) -> None:
    """listItemRuns: every stay of an item in sequence order, with its owner, limit, dispatch,
    attempt and detail as stored; scoped as getItem (another project's token is 403)."""
    ledger = books(api)
    ledger.create_item(tenant=WS, item="R", project="proj-a", title="Runs")
    ledger.create_item(tenant=WS, item="OTHER", project="proj-b", title="Another project")
    ledger.create_item(tenant=OTHER_WS, item="THEIRS", project="proj-a", title="Another tenant")
    start = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    built = {
        "branch": "sortyard/r",
        "pull_request": 12,
        "checks": ["ci"],
        "checks_configured": True,
    }
    reviewed = {"verdict": "changes", "findings": [{"kind": "security"}]}
    stays: list[tuple[str, str | None, int | None, int | None, str | None, dict[str, Any]]] = [
        ("admitted", None, None, None, None, {}),
        ("building", "admitted", 2, 1, "build", built),
        ("reviewing", "building", 3, 1, "review", reviewed),
        ("building", "reviewing", 2, 2, "fix", {"branch": "sortyard/r"}),
    ]
    for sequence, (state, came_from, dispatch, attempt, action, detail) in enumerate(stays, 1):
        declared = verify_table().state(state)
        entered = start + timedelta(hours=sequence)
        transition: dict[str, Any] = {
            "item": "R",
            "tenant": WS,
            "sequence": sequence,
            "state": state,
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": entered.isoformat(),
            "from_state": came_from,
            "from_kind": None if came_from is None else verify_table().state(came_from).kind,
            "cause": "start" if sequence == 1 else "outcome",
            "detail": detail,
        }
        if dispatch is not None:
            transition |= {
                "dispatch": dispatch,
                "attempt": attempt,
                "action": action,
                "deadline": (entered + timedelta(minutes=30)).isoformat(),
            }
        ledger.record(transition)

    reply = api.ws("GET", "/items/R/runs", "viewer")
    assert reply.status == 200, reply.body
    runs = reply.body["items"]
    assert [run["sequence"] for run in runs] == [1, 2, 3, 4]
    assert [(run["state"], run["from_state"], run["owner"]) for run in runs] == [
        ("admitted", None, "scheduler"),
        ("building", "admitted", "executor"),
        ("reviewing", "building", verify_table().state("reviewing").owner),
        ("building", "reviewing", "executor"),
    ]
    assert runs[0]["limit"] == "none"
    assert runs[1]["limit"] == "by risk tier: low 30m, medium 1h, high 2h"
    assert [(run["dispatch"], run["attempt"], run["action"]) for run in runs] == [
        (1, 1, None),  # unnamed: the stay's own sequence, its first attempt
        (2, 1, "build"),
        (3, 1, "review"),
        (2, 2, "fix"),
    ]
    assert [run["cause"] for run in runs] == ["start", "outcome", "outcome", "outcome"]
    assert runs[0]["deadline"] is None
    assert datetime.fromisoformat(runs[1]["deadline"]) == start + timedelta(hours=2, minutes=30)
    # Each stay ends where the next begins; the current one is open.
    for run, after in itertools.pairwise(runs):
        assert run["left_at"] is not None
        assert datetime.fromisoformat(run["left_at"]) == datetime.fromisoformat(after["entered_at"])
    assert runs[-1]["left_at"] is None
    assert datetime.fromisoformat(runs[0]["entered_at"]) == start + timedelta(hours=1)
    # The detail as stored: what the lane runtime recorded, and never a credential's name.
    assert [run["detail"] for run in runs] == [{}, built, reviewed, {"branch": "sortyard/r"}]
    for run in runs:
        assert not [key for key in keys(run["detail"]) if _CREDENTIAL.search(key)], run
        # Nor a value: nothing in it is what a check printed, or credential-shaped.
        assert "output" not in keys(run["detail"]), run
        assert handlers._masked(run["detail"]) == run["detail"], run
    # getItem gives the current stay's detail only; the runs give every one.
    assert api.ws("GET", "/items/R", "viewer").body["detail"] == runs[-1]["detail"]

    # An item not started has no stays.
    assert api.ws("GET", f"/items/{ITEM}/runs", "viewer").body == {"items": []}
    # Scope as getItem: a project-confined token reads its own project's items only.
    assert api.ws("GET", "/items/R/runs", "grooming-agent").status == 200
    refused = api.ws("GET", "/items/OTHER/runs", "grooming-agent")
    assert refused.status == 403, refused.body
    assert api.ws("GET", "/items/OTHER/runs", "admin").status == 200
    assert api.ws("GET", "/items/THEIRS/runs", "viewer").status == 404
    assert api.ws("GET", "/items/NO-SUCH/runs", "viewer").status == 404


# Credential values a failed check printed into its job log: none is returned as printed. The
# first is opaque (no prefix, no name before it): no pattern could tell it from other log text.
_PRINTED = (
    "Zq9vR2mXo7LpWc4nTb8kYs1d",
    "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz",
    "AKIA" + "IOSFODNN7EXAMPLE",
    "hunter2-printed",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
)


@requires_postgres
def test_an_items_runs_withhold_what_a_failed_check_printed_into_its_output(api: Api) -> None:
    """A red CI stay's detail carries what the failed checks said (detail.output, summaries and
    job logs, stored unredacted for the fix brief); listItemRuns never returns it, so no
    credential a check printed there is readable once the item moves on, whatever its shape."""
    ledger = books(api)
    ledger.create_item(tenant=WS, item="LOG", project="proj-a", title="Leaky log")
    opaque, token, pat, aws, password, jwt = _PRINTED
    log = (
        "##[group]Run ./deploy.sh\n"
        f"echo {opaque}\n{opaque}\n"
        f"+ git clone https://x-access-token:{token}@github.com/o/r\n"
        f"curl -H 'Authorization: Bearer {jwt}' https://api.example\n"
        f"export GH_PAT={pat}\n"
        f"AWS_ACCESS_KEY_ID={aws}\n"
        f"DB_PASSWORD={password} psql -c 'select 1'\n"
        "AssertionError: expected 3, got 4\n"
    )
    red = {
        "checks_configured": True,
        "finding": "checks failed: ci",
        "failed": ["ci"],
        "output": {"ci": {"summary": f"token {token} rejected", "log": log}},
        "history": [{"state": "building", "finding": "checks failed: ci", "output": log}],
    }
    declared = verify_table().state("building")
    ledger.record(
        {
            "item": "LOG",
            "tenant": WS,
            "sequence": 1,
            "state": "building",
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": datetime(2026, 12, 1, 9, 0, tzinfo=UTC).isoformat(),
            "from_state": None,
            "from_kind": None,
            "cause": "start",
            "detail": red,
        }
    )
    reply = api.ws("GET", "/items/LOG/runs", "viewer")
    assert reply.status == 200, reply.body
    (run,) = reply.body["items"]
    returned = json.dumps(run["detail"])
    for printed in _PRINTED:
        assert printed not in returned, (printed, run["detail"])
    assert run["detail"]["finding"] == "checks failed: ci"
    assert run["detail"]["failed"] == ["ci"]
    assert "output" not in keys(run["detail"]), run["detail"]
    # A fix history's round does not say whether its names were configured: they are withheld.
    assert run["detail"]["history"] == [{"state": "building", "finding": handlers.NAMES_WITHHELD}]
    # Credential-shaped text in what is returned is masked too.
    masked = handlers._masked({"summary": f"token {token} rejected"})
    assert masked == {"summary": "token *** rejected"}


@requires_postgres
def test_an_items_runs_withhold_the_prose_a_worker_wrote(api: Api) -> None:
    """A fixer is briefed with the failed checks' raw output and a reviewer runs the branch's
    code: what either writes (a stuck `reason`, a finding's `text`) can repeat a credential a
    check printed, in any shape, and so can a finding's key or a verify report's values, and
    GitHub's free-form refusal of a merge (`refusals.said`) can repeat what the branch put in it.
    listItemRuns returns findings as their blocking kind only, a `finding` only in a form the CI
    adapter writes, verify counts only in the worker's shapes, and no reason, in the stay or its
    fix history."""
    ledger = books(api)
    ledger.create_item(tenant=WS, item="SAID", project="proj-a", title="Echoed by a worker")
    opaque = _PRINTED[0]
    found = {"key": opaque.lower(), "kind": "security", "text": f"the log prints {opaque}"}
    noticed = {"key": opaque.lower(), "kind": opaque, "x": opaque}
    stays: list[tuple[str, dict[str, Any]]] = [
        ("reviewing", {"head": "a" * 40, "finding": opaque.lower(), "findings": [found, opaque]}),
        (
            "reviewing",
            {
                "recorded": [found],
                "new": [found],
                "noticed": [noticed],
                "fixed": "10",
                "dropped": 1,
            },
        ),
        ("reviewing", {"fixed": {opaque: True}, "dropped": opaque, "noticed_dropped": [opaque]}),
        ("reviewing", {"new": f"see {opaque}", "noticed": {"x": opaque}, "recorded": [[opaque]]}),
        ("checking", {"finding": "no check run started for head " + "c" * 40}),
        (
            "merging",
            {
                "finding": f"merge refused: {opaque}",
                "refusals": {"head": "d" * 40, "count": 3, "said": opaque},
                "kept": {"refusals": {"head": "d" * 40, "count": 2, "said": f"refused: {opaque}"}},
            },
        ),
        (
            "fixing",
            {
                "head": "b" * 40,
                "reason": f"cannot fix: CI prints {opaque}",
                "history": [{"state": "fixing", "outcome": "stuck", "reason": opaque}],
            },
        ),
    ]
    for sequence, (state, detail) in enumerate(stays, 1):
        declared = verify_table().state(state)
        came_from = None if sequence == 1 else stays[sequence - 2][0]
        ledger.record(
            {
                "item": "SAID",
                "tenant": WS,
                "sequence": sequence,
                "state": state,
                "state_kind": declared.kind,
                "lifecycle": declared.lifecycle,
                "owner": declared.owner,
                "limit": declared.limit.text if declared.limit else None,
                "reason": declared.reason,
                "entered_at": datetime(2026, 12, 1, 9, sequence, tzinfo=UTC).isoformat(),
                "from_state": came_from,
                "from_kind": None if came_from is None else verify_table().state(came_from).kind,
                "cause": "start" if sequence == 1 else "outcome",
                "detail": detail,
            }
        )
    reply = api.ws("GET", "/items/SAID/runs", "viewer")
    assert reply.status == 200, reply.body
    details = [run["detail"] for run in reply.body["items"]]
    assert opaque.lower() not in json.dumps(details).lower(), details
    shown, withheld = {"kind": "security"}, handlers.FINDING_WITHHELD
    assert details == [
        {"head": "a" * 40, "finding": withheld, "findings": [shown]},
        {"recorded": [shown], "new": [shown], "noticed": [{}], "fixed": "10", "dropped": 1},
        {},
        {"new": [], "noticed": [], "recorded": []},
        {"finding": "no check run started for head " + "c" * 40},
        {
            "finding": withheld,
            "refusals": {"head": "d" * 40, "count": 3},
            "kept": {"refusals": {"head": "d" * 40, "count": 2}},
        },
        {"head": "b" * 40, "history": [{"state": "fixing", "outcome": "stuck"}]},
    ]


@requires_postgres
def test_an_items_runs_withhold_check_names_github_reported_and_none_configured(api: Api) -> None:
    """With no checks configured (none on the target, none required on the base) the CI and
    merge adapters take the names GitHub reports for the head's runs, text the branch's code
    chose; listItemRuns returns none of them (failed, checks, nor a finding or wait listing
    them), nor any from a stay that does not say its names are configured."""
    ledger = books(api)
    ledger.create_item(tenant=WS, item="NAMES", project="proj-a", title="Named by the branch")
    opaque = _PRINTED[0]
    stays: list[tuple[str, dict[str, Any]]] = [
        (
            "checking",
            {
                "checks_configured": False,
                "pull_request": 7,
                "finding": f"checks failed: {opaque}",
                "failed": [opaque],
            },
        ),
        ("checking", {"checks_configured": False, "checks": [opaque], "pull_request": 7}),
        ("merging", {"checks_configured": False, "waiting": f"checks failed: {opaque}"}),
        ("checking", {"finding": f"checks failed: {opaque}", "failed": [opaque]}),
    ]
    for sequence, (state, detail) in enumerate(stays, 1):
        declared = verify_table().state(state)
        came_from = None if sequence == 1 else stays[sequence - 2][0]
        ledger.record(
            {
                "item": "NAMES",
                "tenant": WS,
                "sequence": sequence,
                "state": state,
                "state_kind": declared.kind,
                "lifecycle": declared.lifecycle,
                "owner": declared.owner,
                "limit": declared.limit.text if declared.limit else None,
                "reason": declared.reason,
                "entered_at": datetime(2026, 12, 1, 9, sequence, tzinfo=UTC).isoformat(),
                "from_state": came_from,
                "from_kind": None if came_from is None else verify_table().state(came_from).kind,
                "cause": "start" if sequence == 1 else "outcome",
                "detail": detail,
            }
        )
    reply = api.ws("GET", "/items/NAMES/runs", "viewer")
    assert reply.status == 200, reply.body
    details = [run["detail"] for run in reply.body["items"]]
    assert opaque not in json.dumps(details), details
    assert details == [
        {"checks_configured": False, "pull_request": 7, "finding": handlers.NAMES_WITHHELD},
        {"checks_configured": False, "pull_request": 7},
        {"checks_configured": False, "waiting": handlers.NAMES_WITHHELD},
        {"finding": handlers.NAMES_WITHHELD},
    ]


# Long uninterrupted text a job log can carry, each shaped so a scan restarted at every character
# of it is quadratic: a name run, a run of credential words, separators, JWT-like and header heads.
_LONG = 64_000
_UNBROKEN = {
    "name run": "a" * _LONG,
    "dotted name": "a." * (_LONG // 2),
    "credential words": "token" * (_LONG // 5),
    "named runs": "x_token-" * (_LONG // 8),
    "jwt heads": ("eyJ" + "a" * 12 + "-") * (_LONG // 16),
    "separators": "a=" * (_LONG // 2),
    "spaced pair": "password" + " " * _LONG,
    "spaced header": "authorization:" + " " * _LONG,
    "schemes": "bearer " * (_LONG // 7),
}


@pytest.mark.parametrize("text", list(_UNBROKEN.values()), ids=list(_UNBROKEN))
def test_masking_a_long_unbroken_log_takes_time_linear_in_it(text: str) -> None:
    """Masking scans each run of a log once: a 64,000-character run is masked in well under a
    second (rescanned from each character it took minutes), and a credential after it is masked."""
    started = time.perf_counter()
    masked = handlers._masked({"output": {"ci": {"log": text + "\nDB_PASSWORD=hunter2-late"}}})
    assert time.perf_counter() - started < 2.0
    assert "hunter2-late" not in masked["output"]["ci"]["log"]


def item_state(api: Api) -> tuple[Any, ...]:
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT state, sequence FROM sortyard.item WHERE id = %s", (ITEM,)
        ).fetchone()
    assert row is not None
    return tuple(row)


async def post_request(api: Api, role: str, body: Any) -> Any:
    """POST a change request for the item, off the event loop the worker runs on."""
    return await asyncio.to_thread(api.ws, "POST", f"/items/{ITEM}/requests", role, body)


@requires_postgres
def test_a_state_change_request_reaches_the_workflow_as_a_signal_and_no_endpoint_writes_state_directly() -> (  # noqa: E501
    None
):
    """A state change request reaches the workflow as a signal and no endpoint writes state
    directly."""
    # The executor takes the build and stays silent; the decision service grants what a
    # request asks for.
    owners = Owners(script={"building": [SILENT]})

    def grant(question: Any) -> Any:
        owners.questions.append(question)
        request = question.get("request")
        if request is None:
            return None
        return {"answer": request["answer"], "reverse": "Send the opposite request."}

    async def requested(api: Api, engine: Engine) -> tuple[Any, list[dict[str, Any]], Any]:
        # Asking before the item has a workflow is refused, and writes nothing.
        early = await post_request(api, "operator", {"answer": "wait", "reason": "too early"})
        assert (early.status, early.body["reason_code"]) == (409, "no_workflow")

        identifier = await start_item(engine, ITEM, tenant=WS, table=verify_table())
        await until(
            lambda: engine.recorded(identifier),
            lambda r: r.idle and item_state(api) == ("building", 3),
            "the item waiting in building",
        )
        asked = await post_request(
            api, "operator", {"answer": "wait", "reason": "the release is frozen"}
        )
        assert asked.status == 202, asked.body
        # The reply promises delivery, not the change: the row is the workflow's to write.
        await until(
            lambda: engine.recorded(identifier),
            lambda r: r.idle and item_state(api)[0] == "waiting",
            "the workflow acting on the request",
        )
        recorded = await engine.recorded(identifier)
        timeline = await asyncio.to_thread(api.ws, "GET", f"/items/{ITEM}/timeline", "viewer")
        for body in (
            {"answer": "", "reason": "an empty answer"},
            {"reason": "no answer"},
            {"answer": "wait", "reason": "x", "state": "merged"},
        ):
            refused = await post_request(api, "operator", body)
            assert refused.status == 422, refused.body
        viewer = await post_request(api, "viewer", {"answer": "wait", "reason": "a viewer asks"})
        assert viewer.status == 403
        # The request is in the audit log, as the operator's act.
        with psycopg.connect(api.conninfo) as conn:
            audited = conn.execute(
                "SELECT doc -> 'object' ->> 'id', doc -> 'after' ->> 'item_id', doc ->> 'reason'"
                " FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'item_request'"
            ).fetchall()
        assert audited == [(asked.body["id"], ITEM, "the release is frozen")]
        return asked.body, timeline.body["items"], (recorded.signals, item_state(api))

    async def scenario() -> tuple[Any, list[dict[str, Any]], Any]:
        async with time_skipping_engine() as skipping:
            # The service reaches the engine the way it does in production: by its address.
            blocking = BlockingEngine(skipping.target)
            serving = running_api(signal_item=blocking.signal)
            api = next(serving)
            registry = Registry()
            by_owner = {s.owner: owners.owner for s in verify_table().states.values() if s.owner}
            register(
                registry,
                owners=by_owner,
                decide=grant,
                record=books(api).record,
                table=verify_table(),
            )
            worker = asyncio.create_task(skipping.engine.run_worker(registry))
            try:
                return await requested(api, skipping.engine)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                blocking.close()
                next(serving, None)  # lets the harness stop its server and drop its database

    asked, timeline, (signals, state) = asyncio.run(scenario())
    # It reached the workflow as one signal, and the workflow moved the item.
    assert signals == ("sortyard.item.input",)
    assert state == ("waiting", 5)
    moves = [
        (e["transition"]["from"], e["transition"]["to"], e["transition"]["name"]) for e in timeline
    ]
    assert moves[-2:] == [("building", "decision", "request"), ("decision", "waiting", "decision")]
    request = timeline[-2]["facts"]["request"]
    assert request["id"] == asked["id"]
    assert (request["answer"], request["reason"]) == ("wait", "the release is frozen")
    assert request["by"]["kind"] == "operator"
    decision = timeline[-1]["facts"]["decision"]
    assert (decision["answer"], decision["source"]) == ("wait", "policy")
    assert decision["question"]["request"]["id"] == asked["id"]
    assert owners.questions[-1]["cause"] == "request"


@requires_postgres
def test_a_request_is_answered_503_when_the_engine_cannot_be_reached() -> None:
    # Port 1 on this host: nothing listens there. (The call's bound is short: the client may
    # keep trying to connect until it passes.)
    blocking = BlockingEngine("127.0.0.1:1", timeout_seconds=1.0)
    try:
        for api in running_api(signal_item=blocking.signal):
            for _ in range(2):  # the second call tries to connect again; nothing is cached
                reply = api.ws(
                    "POST", f"/items/{ITEM}/requests", "operator", {"answer": "wait", "reason": "x"}
                )
                assert (reply.status, reply.body["reason_code"]) == (503, "engine"), reply.body
            with psycopg.connect(api.conninfo) as conn:
                audited = conn.execute(
                    "SELECT count(*) FROM sortyard.audit_log"
                    " WHERE doc -> 'object' ->> 'kind' = 'item_request'"
                ).fetchone()
            assert audited == (0,)
    finally:
        blocking.close()


def test_no_endpoint_writes_item_state() -> None:
    """Statically: the only item operations that are not reads are the request, admission, a
    queued item's amendment and its credential settings, and no API code writes the item
    tables: admission creates an item, with no state, and an amendment rewrites a queued
    item's links, through the kernel (sortyard.kernel.admission). (The database refuses a
    direct write of state as well: tests/test_ledger_projection.py.)"""
    item_ops = {
        op.operation_id: op.method
        for op in permissions.OPERATIONS.values()
        if "/items" in op.path or op.path.endswith("/queue")
    }
    assert item_ops == {
        "getProjectQueue": "GET",
        "listItems": "GET",
        "getItem": "GET",
        "getItemTimeline": "GET",
        "getItemFindings": "GET",
        "getItemLog": "GET",
        "listItemRequests": "GET",
        "listItemRuns": "GET",
        "requestItemChange": "POST",
        "amendItem": "POST",
        "admitItem": "POST",
        # The item's credential settings (SY-DEC-028 (3)): its own table, never its state.
        "updateItemCredentialSetting": "PUT",
    }
    assert set(item_ops) <= set(handlers.HANDLERS)
    writes = re.compile(
        r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+sortyard\.item(_run|_link)?\b"
        r"|record_item_transition",
        re.IGNORECASE,
    )
    for path in [*sorted((SRC / "api").glob("*.py")), SRC / "services" / "api.py"]:
        tree = ast.parse(path.read_text())
        strings = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        assert not [text for text in strings if writes.search(text)], path.name
        # The ledger's writer is not reachable from the API: only its two reads are used.
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        used |= {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        assert not used & {"Ledger", "create_item", "event_for"}, path.name
