"""Acceptance (sy-withdraw-on-unknown-need): an item held by the planning stage (G3) on an
`unknown-need` question can be withdrawn.

Before, the shipped table listed only add-to-set, re-scope and proceed for the cause
`unknown-need`, so requestItemChange refused `withdraw` (422) and a person who decided the work
should not run had to give a false answer or wait for the limit. Now `withdraw` is one of the
answers: the request answers 202, and the item ends `withdrawn` with the reason on its timeline,
holding no lane slot. The three other answers are as they were.

Cases 1 and 2 are user flows through the product's entry points (tests/runtime_harness.py): items
are admitted over the API, the kernel service plans them on the strict fakes, a person reads the
question (getItem) and answers it (requestItemChange). Case 3 adopts the shipped table under the
shipped policy through the definitions API.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import handlers
from sortyard.kernel import policy, states
from tests.api_harness import Api, FakeStarts, running_api
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
from tests.worker_harness import LANE as WORKER_LANE

UNDECLARED = "service:metrics-api"  # a need the lane file (runtime_harness.LANE) does not declare
REASON = "The metrics work is not ours to run: withdrawn on the unknown need."
ANSWERS = ["add-to-set", "re-scope", "proceed", "withdraw"]


def get(w: World, item: str) -> dict[str, Any]:
    reply = w.api.ws("GET", f"/items/{item}", "viewer")
    assert reply.status == 200, reply.body
    body: dict[str, Any] = reply.body
    return body


def ask(w: World, item: str) -> dict[str, Any]:
    """The question getItem shows for an item the planner held on an unknown need."""
    seen = get(w, item)
    assert seen["state"] == "escalated", seen["state"]
    question: dict[str, Any] = seen["question"]
    assert question["cause"] == "unknown-need", question
    assert question["answers"] == ANSWERS, question
    return question


def request(w: World, item: str, answer: str, reason: str) -> Any:
    body = {"answer": answer, "reason": reason}
    return w.api.ws("POST", f"/items/{item}/requests", "operator", body)


@requires_postgres
def test_case_1_and_2_withdraw_on_an_unknown_need_question_ends_the_item_withdrawn_and_the_other_answers_are_unchanged(  # noqa: E501
    tmp_path: pathlib.Path,
) -> None:
    given = {"W": "withdraw", "P": "proceed", "S": "add-to-set"}

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:  # the shipped table
            for item in given:
                assert w.admit(item, needs=[UNDECLARED]).status == 201, item
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: all(w.states().get(i) == "escalated" for i in given),
                    "the three asked",
                )
                for item, answer in given.items():
                    ask(w, item)
                    reason = REASON if answer == "withdraw" else f"{item}: {answer}"
                    reply = request(w, item, answer, reason)
                    assert reply.status == 202, (item, reply.body)
                await drive(
                    w,
                    service,
                    lambda: (
                        w.states().get("W") == "withdrawn"
                        and w.states().get("P") == "merged"
                        and w.states().get("S") == "waiting"
                    ),
                    "the answers applied",
                )
                # W holds no slot: the lane's two slots both go to items admitted after it,
                # while P is done and S waits (which gives its slot back).
                for item in ("A", "B"):
                    assert w.admit(item).status == 201, item
                w.held |= {"A", "B"}
                await drive(
                    w,
                    service,
                    lambda: (w.states().get("A"), w.states().get("B")) == ("building", "building"),
                    "A and B building on the lane's two slots",
                )
            finally:
                await service.kill()

            # CASE 1: W ends withdrawn, its timeline shows the withdraw and the reason.
            assert get(w, "W")["state"] == "withdrawn"
            path = w.path("W")
            assert path[:3] == ["planning", "decision", "escalated"], path
            assert path[-2:] == ["decision", "withdrawn"], path
            timeline = w.timeline("W")
            assert timeline[-1]["transition"]["to"] == "withdrawn"
            told = json.dumps(timeline[-2:])
            assert "withdraw" in told and REASON in told, told
            assert "W" not in [brief["item"] for brief in w.ran]  # never built
            # CASE 2: proceed queues and merges; add-to-set waits.
            assert "admitted" in w.path("P")[3:]
            assert w.path("S")[-1] == "waiting"

    asyncio.run(scenario())


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({WORKER_LANE.name: WORKER_LANE}, FakeStarts()))


@requires_postgres
def test_case_3_the_shipped_table_adopts_with_the_shipped_policy_and_the_operator_may_withdraw(
    api: Api,
) -> None:
    table = states.shipped_text()
    assert states.shipped().state("decision").answers["unknown-need"] == tuple(ANSWERS)
    # The nobody-to-answer check (sortyard#263) passes for the shipped table and policy.
    for base, text in (
        ("/definitions/state-table", table),
        ("/definitions/decision-policy", policy.shipped_text()),
    ):
        reply = api.ws("POST", f"{base}/versions", "admin", {"text": text})
        assert reply.status == 201, reply.body
    # The shipped policy grants withdraw on this cause to an operator.
    asked = {"cause": "request", "request": {}}  # as requestItemChange asks it (test_planner)
    assert policy.grants(policy.shipped(), asked, "withdraw", "operator")


@requires_postgres
def test_the_options_an_unknown_need_question_publishes_are_those_of_the_items_pinned_table(
    tmp_path: pathlib.Path,
) -> None:
    """An item admitted under an adopted table whose unknown-need answers omit withdraw is not
    offered withdraw: getItem's options are the answers requestItemChange takes, and a withdraw
    is refused (422) on that table."""
    shipped = states.shipped_text()
    line = 'unknown-need = ["add-to-set", "re-scope", "proceed", "withdraw"]'
    assert line in shipped
    without = shipped.replace(line, 'unknown-need = ["add-to-set", "re-scope", "proceed"]')

    async def scenario() -> None:
        async with world(tmp_path, adopted=without) as w:
            assert w.admit("N", needs=[UNDECLARED]).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("N") == "escalated", "N asked")
            finally:
                await service.kill()
            seen = get(w, "N")
            assert seen["question"]["answers"] == ANSWERS[:3], seen["question"]
            options = seen["detail"]["question"]["detail"]["options"]
            assert options == ANSWERS[:3], options
            assert request(w, "N", "withdraw", REASON).status == 422

    asyncio.run(scenario())
