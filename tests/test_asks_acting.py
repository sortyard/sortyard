"""Acceptance (sy-hiccups-recheck-asks-v2, CASE 9; owner intent I132 and its addendum): a
project's open asks say who acts.

listProjectAsks gives each ask of an escalated item (a state a person owns) an `acting` field,
from the cause of the question its stay recorded: a hiccup of the factory (a review held as
unanswered-after-fix, a failing check a fixer answered unrelated-failure) is
`needs-intervention`; a real decision (an undeclared need's add-to-set, re-scope or proceed, and
every other question) is `person-must-answer`. An ask that is not a person's stay names none.

Items are admitted over the API and set in their states as their workflow's record step would
(tests/kernel_db.py); the asks are read over the API as a person reads them.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.kernel.item import workflow_id
from tests.api_harness import WS, Api, FakeSignals, FakeStarts, running_api
from tests.kernel_db import SPEC, enter
from tests.pg import requires_postgres
from tests.worker_harness import LANE

pytestmark = requires_postgres


@pytest.fixture
def api() -> Iterator[Api]:
    holder: dict[str, str] = {}
    kernel = handlers.Kernel(
        {LANE.name: LANE}, FakeStarts(), connect=lambda: psycopg.connect(holder["conninfo"])
    )
    serving = running_api(signal_item=FakeSignals(set()), kernel=kernel)
    api = next(serving)
    holder["conninfo"] = api.conninfo
    yield api
    next(serving, None)


def held(api: Api, item: str, state: str, detail: dict[str, Any]) -> None:
    body = {
        "id": item,
        "project_id": "proj-a",
        "title": item,
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
    }
    reply = api.ws("POST", "/items", "operator", body)
    assert reply.status == 201, reply.body
    assert api.signals is not None
    api.signals.running.add(workflow_id(WS, item))
    connect = functools.partial(psycopg.connect, api.conninfo)
    enter(connect, item, "admitted")
    enter(connect, item, state, detail=detail)


def escalated(state: str, outcome: str) -> dict[str, Any]:
    """An escalated stay's detail: the question a person must answer, as the workflow records."""
    question = {
        "state": state,
        "cause": "outcome",
        "outcome": outcome,
        "action": None,
        "detail": {"head": "a" * 40},
    }
    return {"need": "a-different-answer", "question": question}


def test_open_asks_say_who_acts(api: Api) -> None:
    held(api, "after-fix", "escalated", escalated("reviewing", "unanswered-after-fix"))
    held(api, "unrelated", "escalated", escalated("fixing", "unrelated-failure"))
    held(api, "unknown", "escalated", escalated("planning", "unknown-need"))
    held(api, "working", "building", {})  # not an ask: no person is asked

    reply = api.ws("GET", "/projects/proj-a/asks", "viewer")
    assert reply.status == 200, reply.body
    found = {ask["item_id"]: ask for ask in reply.body["asks"]}
    assert set(found) == {"after-fix", "unrelated", "unknown"}, found
    assert found["after-fix"]["acting"] == "needs-intervention"
    assert found["unrelated"]["acting"] == "needs-intervention"
    assert found["unknown"]["acting"] == "person-must-answer"
    # The cause each is asked under is the one its question recorded.
    assert found["after-fix"]["cause"] == "unanswered-after-fix"
    assert found["unknown"]["cause"] == "unknown-need"
