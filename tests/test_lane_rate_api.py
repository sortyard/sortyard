"""Acceptance (sy-lane-hour-rate, I119): merges per busy lane-hour, through the API.

getLaneRate (GET /v1/workspaces/{workspace_id}/lane-rate?since=&until=) is called over HTTP
against the API service and a real Postgres; each item is admitted to a lane (its item_spec
row) and its stays are recorded through the ledger's one record step, as the item workflow
records them, dated in the past. Every number is computed on the call: nothing is stored.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.api_harness import WS, Api, running_api
from tests.pg import requires_postgres
from tests.test_api_throughput import Items

T0 = datetime(2026, 3, 2, 8, tzinfo=UTC)


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def on_lane(api: Api, items: Items, item: str, lane: str, *stays: tuple[str, datetime]) -> None:
    items.ledger.create_item(tenant=WS, item=item, project="proj-a", title=f"Item {item}")
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.item_spec (workspace_id, item_id, lane, repository, base,"
            " needs, spec) VALUES (%s, %s, %s, 'o/r', 'main', '[]', '{}')",
            (WS, item, lane),
        )
    for state, at in stays:
        items.enter(item, state, at)


def rate(api: Api, since: datetime, until: datetime) -> dict[str, Any]:
    query = urllib.parse.urlencode({"since": since.isoformat(), "until": until.isoformat()})
    reply = api.ws("GET", f"/lane-rate?{query}", "viewer")
    assert reply.status == 200, reply.body
    return {lane["lane"]: lane for lane in reply.body["lanes"]}


@requires_postgres
def test_case_1_two_items_merged_an_hour_after_admission(api: Api) -> None:
    """CASE 1: two items of one lane, each merged one hour after admission, at different
    times: merged 2, busy hours 2.0, rate 1.0."""
    items = Items(api)
    on_lane(api, items, "a", "busy", ("admitted", T0), ("merged", T0 + timedelta(hours=1)))
    on_lane(
        api,
        items,
        "b",
        "busy",
        ("admitted", T0 + timedelta(hours=3)),
        ("merged", T0 + timedelta(hours=4)),
    )
    lane = rate(api, T0 - timedelta(hours=1), T0 + timedelta(hours=10))["busy"]
    assert lane["merged"] == 2
    assert lane["ended_otherwise"] == 0
    assert lane["busy_hours"] == 2.0
    assert lane["merges_per_busy_hour"] == 1.0


@requires_postgres
def test_case_2_items_open_at_once_count_both_slots(api: Api) -> None:
    """CASE 2: two items of one lane open at the same time: busy hours add per item."""
    items = Items(api)
    for item in ("a", "b"):
        on_lane(api, items, item, "wide", ("admitted", T0), ("merged", T0 + timedelta(hours=2)))
    on_lane(api, items, "w", "wide", ("admitted", T0), ("withdrawn", T0 + timedelta(hours=1)))
    lane = rate(api, T0, T0 + timedelta(hours=5))["wide"]
    assert (lane["merged"], lane["ended_otherwise"]) == (2, 1)
    assert lane["busy_hours"] == 5.0
    assert lane["merges_per_busy_hour"] == 0.4


@requires_postgres
def test_case_3_item_open_at_until_counts_to_until(api: Api) -> None:
    """CASE 3: an item still open at `until` counts its time up to `until` and is not merged;
    one merged after `until` is not counted as merged either."""
    items = Items(api)
    on_lane(api, items, "open", "slow", ("admitted", T0))
    on_lane(
        api,
        items,
        "late",
        "slow",
        ("admitted", T0 + timedelta(hours=1)),
        ("merged", T0 + timedelta(hours=9)),
    )
    lane = rate(api, T0, T0 + timedelta(hours=3))["slow"]
    assert lane["merged"] == 0
    assert lane["busy_hours"] == 5.0
    assert lane["merges_per_busy_hour"] == 0.0


@requires_postgres
def test_case_4_lane_with_nothing_in_window_is_listed_with_zeros(api: Api) -> None:
    """CASE 4: a lane with no item in the window is listed with zeros, not omitted: one whose
    items all ended before the window, and the deployment's own lane with no item at all."""
    items = Items(api)
    on_lane(api, items, "old", "quiet", ("admitted", T0), ("merged", T0 + timedelta(hours=1)))
    lanes = rate(api, T0 + timedelta(days=1), T0 + timedelta(days=2))
    zeros = {"merged": 0, "ended_otherwise": 0, "busy_hours": 0.0, "merges_per_busy_hour": 0.0}
    for name in ("quiet", "example"):
        assert {k: lanes[name][k] for k in zeros} == zeros


@requires_postgres
def test_rate_and_busy_hours_come_from_unrounded_seconds(api: Api) -> None:
    """Neither field is rounded before division: one merge over 60 busy seconds is 60 merges
    per busy hour, and one over 0.1 busy seconds is not rounded away to zero."""
    items = Items(api)
    on_lane(api, items, "m", "quick", ("admitted", T0), ("merged", T0 + timedelta(seconds=60)))
    tick = timedelta(milliseconds=100)
    on_lane(api, items, "t", "tiny", ("admitted", T0), ("merged", T0 + tick))
    lanes = rate(api, T0, T0 + timedelta(hours=1))
    assert lanes["quick"]["busy_hours"] == pytest.approx(60 / 3600)
    assert lanes["quick"]["merges_per_busy_hour"] == pytest.approx(60.0)
    assert lanes["tiny"]["busy_hours"] == pytest.approx(0.1 / 3600)
    assert lanes["tiny"]["merges_per_busy_hour"] == pytest.approx(36000.0)


@requires_postgres
@pytest.mark.parametrize(
    ("since", "until"),
    [
        ("0001-01-01T00:00:00+01:00", "2026-03-02T00:00:00+00:00"),
        ("2026-03-02T00:00:00+00:00", "9999-12-31T23:30:00-01:00"),
    ],
)
def test_an_instant_outside_the_utc_range_is_a_400(api: Api, since: str, until: str) -> None:
    """A date-time whose offset carries it outside the UTC range is refused with 400."""
    query = urllib.parse.urlencode({"since": since, "until": until})
    reply = api.ws("GET", f"/lane-rate?{query}", "viewer")
    assert reply.status == 400, reply.body
