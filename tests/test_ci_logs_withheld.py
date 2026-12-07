"""Acceptance (sy-ci-logs-withheld): raw CI logs are served by no read, now or after a rollback.

The review of the estate pin of 358f800 found two exposures of the raw logs C3 records, which can
repeat any credential a check printed:

1. getItem served the current stay's detail through `_evidence` only, so a red stay's `output`,
   a red-on-base wait's base log and an unrelated-failure decision's check and fixer logs were
   returned. It now serves the detail as listItemRuns does.
2. A rollback to fee0fc9 serves stored records with that release's listItemRuns filter, which
   withholds `output` at any depth but not the key names 358f800 added. The raw logs are now
   stored nested under an `output` key; the readers (the fix brief, the decision) take both
   that shape and the flat one 358f800 wrote. This covers fee0fc9's listItemRuns only: its
   getItem and getItemTimeline serve `output` (as they did for its own red stays), so once the
   one redaction (audit S1) is installed, the release that carries it is the rollback floor for
   item reads (estate-gitops README).
"""

from __future__ import annotations

import functools
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.kernel.item import (
    BASE_LOG,
    CHECK_LOG,
    FIXER_LOG,
    NEED,
    RED_ON_BASE,
    UNRELATED,
    log_of,
)
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import load, shipped_text
from sortyard.lane.github import CiAdapter
from sortyard.lane.worker import FIX, Work, WorkerConfig, brief
from tests.api_harness import WS, Api, running_api
from tests.pg import requires_postgres
from tests.test_item_workflow import Fakes, stopped_or_merged
from tests.test_lane_github import LANE, REPO, TENANT
from tests.test_red_carries_failure import TEST, world
from tests.test_red_on_base import red_on_base
from tests.verify_table import verify_table

TABLE = load(shipped_text())
H = "a" * 40
TOKEN = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"  # credential-shaped
OPAQUE = "opaque-7f3c1e9a-printed-by-a-check"  # no pattern recognises it
WHY = f"fails the same way on main; the log said {OPAQUE}"
LOG = f"{TEST}\n+ echo {OPAQUE}\n{OPAQUE}\nGITHUB_TOKEN={TOKEN}\n"
OUTPUT = {"checks": [{"check": "test", "log": LOG, "failure": {"failed_tests": [TEST]}}]}
FIXER = {"outcome": UNRELATED, "head": H, "answers": {"codes": "u", "reasons": {"0": WHY}}}
# fee0fc9's listItemRuns rule for printed text (its PRINTED): withheld at any depth by key.
FEE0FC9_PRINTED = frozenset({"output", "reason", "said", "reasons"})


def fee0fc9_shown(value: Any) -> Any:
    """`value` as fee0fc9's `_shown` serves it, for what it prints: every key of its PRINTED
    withheld, at any depth (the rest of its rules only narrow further)."""
    if isinstance(value, dict):
        return {k: fee0fc9_shown(v) for k, v in value.items() if k not in FEE0FC9_PRINTED}
    if isinstance(value, list):
        return [fee0fc9_shown(v) for v in value]
    return value


def leaks(value: Any) -> list[str]:
    said = json.dumps(value, default=str)
    return [secret for secret in (TOKEN, OPAQUE, WHY, LOG) if secret in said]


def outside_output(value: Any, inside: bool = False) -> Iterator[Any]:
    """Every leaf of `value` under no key fee0fc9 withholds (`output`, or a worker's `reasons`)
    at any depth."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield from outside_output(inner, inside or key in FEE0FC9_PRINTED)
    elif isinstance(value, list):
        for inner in value:
            yield from outside_output(inner, inside)
    elif not inside:
        yield value


# The records a stay holds, as each release writes them.
RED = {"head": H, "finding": "checks failed: test", "failed": ["test"], "output": OUTPUT}
BASE_WAIT_NEW = {"need": "base-green", "base": "main", "base_head": H, BASE_LOG: {"output": LOG}}
BASE_WAIT_OLD = {"need": "base-green", "base": "main", "base_head": H, "base_output": LOG}
DECIDED_NEW = {**RED, **FIXER, CHECK_LOG: {"output": OUTPUT}, FIXER_LOG: {"output": FIXER}}
DECIDED_OLD = {**RED, **FIXER, "check_output": OUTPUT, "fixer_output": FIXER}


def asked(detail: dict[str, Any]) -> dict[str, Any]:
    """An escalated stay's detail: the question a person must answer, as the workflow keeps it."""
    question = {"state": "fixing-checks", "cause": "outcome", "outcome": UNRELATED}
    return {"need": NEED, "question": {**question, "detail": detail}}


def record(ledger: Ledger, item: str, state: str, detail: dict[str, Any]) -> None:
    """A new item whose one stay, in `state`, holds `detail`, as its workflow would record it."""
    ledger.create_item(tenant=WS, item=item, project="proj-a", title=item)
    declared = verify_table().state(state)
    ledger.record(
        {
            "item": item,
            "tenant": WS,
            "sequence": 1,
            "state": state,
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": datetime(2026, 12, 7, 9, 0, tzinfo=UTC).isoformat(),
            "from_state": None,
            "from_kind": None,
            "cause": "start",
            "detail": detail,
        }
    )


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


@requires_postgres
def test_get_item_serves_none_of_a_red_stays_base_or_decision_logs(api: Api) -> None:
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    held: dict[str, tuple[str, dict[str, Any]]] = {
        "RED": ("checking", RED),
        "BASE-NEW": ("waiting", BASE_WAIT_NEW),
        "BASE-OLD": ("waiting", BASE_WAIT_OLD),
        "ASKED-NEW": ("escalated", asked(DECIDED_NEW)),
        "ASKED-OLD": ("escalated", asked(DECIDED_OLD)),
    }
    for item, (state, detail) in held.items():
        record(ledger, item, state, detail)
    for item, (state, _) in held.items():
        reply = api.ws("GET", f"/items/{item}", "viewer")
        assert reply.status == 200, reply.body
        got = reply.body
        assert got["state"] == state
        assert not leaks(got), (item, got["detail"])
        # Served as listItemRuns serves the same stay.
        (run,) = api.ws("GET", f"/items/{item}/runs", "viewer").body["items"]
        assert got["detail"] == run["detail"], item
    red = api.ws("GET", "/items/RED", "viewer").body["detail"]
    # The check names are shown as listItemRuns shows them: these are not marked configured.
    assert red["head"] == H and red["finding"] == handlers.NAMES_WITHHELD
    base = api.ws("GET", "/items/BASE-NEW", "viewer").body["detail"]
    assert base["need"] == "base-green" and base["base_head"] == H
    # The decision question still reads: its state, cause and outcome, and the fix's codes.
    question = api.ws("GET", "/items/ASKED-NEW", "viewer").body["detail"]["question"]
    assert (question["state"], question["cause"], question["outcome"]) == (
        "fixing-checks",
        "outcome",
        UNRELATED,
    )
    assert question["detail"]["answers"] == {"codes": "u"}


def test_the_raw_logs_are_stored_only_under_output_keys_and_fee0fc9_withholds_them() -> None:
    # The red-on-base wait the CI adapter records (C3).
    with world() as w:
        red_on_base(w)
        ci = CiAdapter(w.port, w.target_of)
        call = {"tenant": TENANT, "item": "ITEM-1", "state": "checking-after-fix", "dispatch": 3}
        stay = {"outcomes": sorted(TABLE.states["checking-after-fix"].next)}
        on_base = ci({**call, "cause": "outcome", "detail": stay})
    assert on_base is not None and on_base["outcome"] == RED_ON_BASE
    wait = on_base["detail"]
    assert TEST in json.dumps(log_of(wait, BASE_LOG))
    assert "base_output" not in wait
    assert not any(TEST in str(leaf) for leaf in outside_output(wait))
    for shown in (fee0fc9_shown(wait), handlers._shown(wait)):
        assert TEST not in json.dumps(shown), shown

    # The unrelated-failure decision the item workflow records (C3).
    red = {"outcome": "red", "detail": RED}
    unrelated = {"outcome": UNRELATED, "detail": dict(FIXER)}
    fakes = Fakes(script={"checking": [red], "fixing-checks": [unrelated]})
    assert stopped_or_merged(fakes, TABLE) == "escalated"
    (question,) = fakes.questions
    detail = question["detail"]
    assert "check_output" not in detail and "fixer_output" not in detail
    assert log_of(detail, CHECK_LOG) == OUTPUT and log_of(detail, FIXER_LOG) == FIXER
    assert not [leaf for leaf in outside_output(detail) if leaks(leaf)]
    # Every record the workflow wrote (the decision, the escalated stay) under either filter.
    assert any(leaks(event) for event in fakes.events)
    for event in fakes.events:
        assert not leaks(fee0fc9_shown(event)), event
        assert not leaks(handlers._shown(event)), event


def test_the_fix_brief_and_the_decision_read_the_logs_in_either_shape() -> None:
    # The readers take the nested shape and the flat one 358f800 wrote.
    for wait in (BASE_WAIT_NEW, BASE_WAIT_OLD):
        assert log_of(wait, BASE_LOG) == LOG
    for decided in (DECIDED_NEW, DECIDED_OLD):
        assert log_of(decided, CHECK_LOG) == OUTPUT
        assert log_of(decided, FIXER_LOG) == FIXER
    assert log_of({}, CHECK_LOG) is None and log_of(None, FIXER_LOG) is None

    # A fix briefed from a decision's detail (either shape, with or without its own `output`)
    # is handed the failed checks' log once, as the stay's `output`.
    config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
    call = {"tenant": TENANT, "item": "ITEM-1", "state": "fixing-checks", "dispatch": 5}
    outcomes = sorted(TABLE.states["fixing-checks"].next)
    for decided in (DECIDED_NEW, DECIDED_OLD):
        for detail in (decided, {k: v for k, v in decided.items() if k != "output"}):
            sent = {**call, "attempt": 0, "detail": {**detail, "outcomes": outcomes}}
            made = brief(FIX, Work(LANE, REPO, {"outcome": "o"}), sent, config)
            handed = made["finding"]
            assert handed["output"] == OUTPUT
            assert CHECK_LOG not in handed and "check_output" not in handed
            assert json.dumps(handed).count(TOKEN) == 1  # the check's log once, not twice

    # The decision carries both logs, in the new shape, beside the stay's own `output`.
    fakes = Fakes(
        script={
            "checking": [{"outcome": "red", "detail": RED}],
            "fixing-checks": [{"outcome": UNRELATED, "detail": dict(FIXER)}],
        }
    )
    assert stopped_or_merged(fakes, TABLE) == "escalated"
    (question,) = fakes.questions
    assert question["detail"][CHECK_LOG] == {"output": OUTPUT}
    assert question["detail"][FIXER_LOG] == {"output": FIXER}
    assert question["detail"]["output"] == OUTPUT
