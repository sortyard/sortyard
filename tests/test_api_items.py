"""An item's review verdict as the API gives it (SY-REVIEW-VERDICT-RECORDED): the verdict a
full review gave, and its evidence, is on the reviewing stay of getItemTimeline, and getItem
gives the latest one beside the current stay's detail."""

from __future__ import annotations

import functools
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import shipped
from sortyard.lane.worker import WORKER_OUTPUT, review_record
from tests.api_harness import ITEM, WS, Api, running_api
from tests.pg import requires_postgres

HEAD = "ab" * 20


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def walk(api: Api, *stays: tuple[str, dict[str, Any], dict[str, Any] | None]) -> None:
    """Record the item `ITEM` entering each state in turn, with its detail and what it leaves
    on the stay before (`left_detail`), as its workflow's record step would."""
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    start, before = datetime.now(UTC) - timedelta(hours=1), None
    for sequence, (state, detail, left) in enumerate(stays, start=1):
        declared = shipped().state(state)
        ledger.record(
            {
                "item": ITEM,
                "tenant": WS,
                "sequence": sequence,
                "state": state,
                "state_kind": declared.kind,
                "lifecycle": declared.lifecycle,
                "owner": declared.owner,
                "limit": declared.limit.text if declared.limit else None,
                "reason": declared.reason,
                "entered_at": (start + timedelta(minutes=sequence)).isoformat(),
                "from_state": before,
                "from_kind": shipped().state(before).kind if before else None,
                "cause": "start" if sequence == 1 else "outcome",
                "outcome": None if sequence == 1 else "done",
                "detail": detail,
                **({"left_detail": left} if left is not None else {}),
            }
        )
        before = state


@requires_postgres
def test_get_item_timeline_returns_the_review_verdict_and_its_evidence_on_the_reviewing_stay(
    api: Api,
) -> None:
    """getItemTimeline returns the review verdict and its evidence on the reviewing stay."""
    approve = {
        "data": WORKER_OUTPUT,
        "verdict": "approve",
        "checked": ["no secret reaches the log"],
        "evidence": ["pytest tests: 12 passed"],
    }
    findings = {
        "data": WORKER_OUTPUT,
        "verdict": "findings",
        "findings": [{"key": "missing-test", "text": "The change has no test."}],
    }
    walk(
        api,
        ("admitted", {}, None),
        ("reviewing", {"head": HEAD}, None),
        ("fixing", {"head": HEAD, "finding": "missing-test"}, {"review": findings}),
        ("reviewing", {"head": HEAD}, None),
        ("merging", {"head": HEAD}, {"review": approve}),
    )
    timeline = api.ws("GET", f"/items/{ITEM}/timeline", "viewer")
    assert timeline.status == 200, timeline.body
    events = timeline.body["items"]
    assert [(e["transition"]["to"], e["facts"].get("review")) for e in events] == [
        ("admitted", None),
        ("reviewing", findings),
        ("fixing", None),
        ("reviewing", approve),
        ("merging", None),
    ]
    # The run keeps it as it closed; the item's current stay is the one after it, and getItem
    # gives the latest verdict beside it, with the reviewing stay that keeps it.
    item = api.ws("GET", f"/items/{ITEM}", "viewer")
    assert item.status == 200, item.body
    assert item.body["state"] == "merging" and item.body["detail"] == {"head": HEAD}
    assert item.body["review"] == {**approve, "sequence": 4}


@requires_postgres
def test_get_item_gives_the_findings_verdict_once_the_item_moved_on_to_fixing(api: Api) -> None:
    """A findings verdict moves the item to fixing; getItem still gives that verdict. Before
    any full review it gives none."""
    walk(api, ("admitted", {}, None), ("reviewing", {"head": HEAD}, None))
    before = api.ws("GET", f"/items/{ITEM}", "viewer")
    assert before.status == 200, before.body
    assert before.body["review"] is None
    # Worker output the ledger could not store as it was said (NUL, an unpaired surrogate) is
    # made storable by the record, so the transition that keeps it is not refused.
    findings = review_record(
        {"outcome": "findings", "findings": [{"key": "missing-test", "text": "no\x00 test\ud800"}]}
    )
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    declared = shipped().state("fixing")
    ledger.record(
        {
            "item": ITEM,
            "tenant": WS,
            "sequence": 3,
            "state": "fixing",
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": datetime.now(UTC).isoformat(),
            "from_state": "reviewing",
            "from_kind": shipped().state("reviewing").kind,
            "cause": "outcome",
            "outcome": "findings",
            "detail": {"head": HEAD, "finding": "missing-test"},
            "left_detail": {"review": findings},
        }
    )
    item = api.ws("GET", f"/items/{ITEM}", "viewer")
    assert item.status == 200, item.body
    assert item.body["state"] == "fixing"
    assert item.body["review"] == {
        "data": WORKER_OUTPUT,
        "verdict": "findings",
        "findings": [{"key": "missing-test", "text": "no test\ufffd"}],
        "sequence": 2,
    }
