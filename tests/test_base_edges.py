"""Acceptance (trust T4): the three edges the post-hoc review of sortyard#229 found.

- An identical retry of an item on a base its lane no longer takes starts no workflow: the
  engine that lost the original does not get a replacement on the excluded base.
- `@` is a branch name git takes (`git check-ref-format --branch @`): a lane may list it.
- A base that is no branch name (a NUL in it, an unpaired surrogate, null, empty) is refused
  422 malformed-base before anything reads with it, never a 500.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import handlers
from sortyard.kernel.capabilities import Lane, load
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.kernel_db import SPEC
from tests.pg import requires_postgres
from tests.runtime_harness import LANE as LANE_TEXT

OPEN = load(LANE_TEXT)
FENCED = load(LANE_TEXT.replace("slots = 2", 'slots = 2\nbases = ["main"]'))


def body(item: str, **over: Any) -> dict[str, Any]:
    return {
        "id": item,
        "project_id": "proj-a",
        "title": "Count to ten",
        "lane": "walwarden",
        "repository": "walwarden/app",
        "spec": SPEC,
        **over,
    }


@pytest.fixture
def world() -> Iterator[tuple[Api, dict[str, Lane], FakeStarts]]:
    lanes: dict[str, Lane] = {"walwarden": OPEN}
    starts = FakeStarts()
    for api in running_api(kernel=handlers.Kernel(lanes, starts)):
        yield api, lanes, starts


@requires_postgres
def test_a_retry_on_a_base_the_lane_now_excludes_starts_no_workflow(
    world: tuple[Api, dict[str, Lane], FakeStarts],
) -> None:
    api, lanes, starts = world
    first = api.ws("POST", "/items", "operator", body("STAGE-1", base="staging"))
    assert first.status == 201, first.body
    assert [s[1] for s in starts.started] == ["STAGE-1"]
    lanes["walwarden"] = FENCED  # the lane is tightened to main
    starts.started.clear()  # and the engine has lost the item's workflow
    again = api.ws("POST", "/items", "operator", body("STAGE-1", base="staging"))
    assert again.status == 200, again.body  # still answered as admitted, idempotently
    assert starts.started == []  # but nothing started on the excluded base
    # On an allowed base, a retry whose workflow is gone starts it again, as before.
    lanes["walwarden"] = OPEN
    allowed = api.ws("POST", "/items", "operator", body("STAGE-1", base="staging"))
    assert allowed.status == 200 and [s[1] for s in starts.started] == ["STAGE-1"]


def test_at_is_a_branch_a_lane_may_list() -> None:
    done = subprocess.run(
        ["git", "check-ref-format", "--branch", "@"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0
    listed = load(LANE_TEXT.replace("slots = 2", 'slots = 2\nbases = ["@", "main"]'))
    assert listed.bases == ("@", "main")


@requires_postgres
def test_a_base_with_a_nul_is_refused_422_never_500(
    world: tuple[Api, dict[str, Lane], FakeStarts],
) -> None:
    api, lanes, starts = world
    for lane in (OPEN, FENCED):  # with no check-limit: the history lookup would read the base
        assert lane.check_limit is None
        lanes["walwarden"] = lane
        # A NUL, an unpaired surrogate (not UTF-8), null, empty: each the admission's 422.
        for base in ("ma\x00in", "ma\ud800in", None, ""):
            reply = api.ws("POST", "/items", "operator", body("NUL-1", base=base))
            assert reply.status == 422, (base, reply.body)
            assert reply.body["reason_code"] == "admission", (base, reply.body)
            assert any(r.startswith("malformed-base") for r in reply.body["reasons"]), base
    # Left out, the base is main, as before.
    lanes["walwarden"] = OPEN
    admitted = api.ws("POST", "/items", "operator", {**body("MAIN-1")})
    assert admitted.status == 201 and admitted.body["base"] == "main"
    assert [s[1] for s in starts.started] == ["MAIN-1"]
    assert WS
