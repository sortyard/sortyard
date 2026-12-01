"""Acceptance: getItemTimeline returns the review verdict and its evidence on the reviewing
stay (the move out of `reviewing` carries the reviewer's `checked` and `evidence`, marked as
worker output)."""

from __future__ import annotations

import asyncio
import pathlib

from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive, world
from tests.test_lane_runtime import all_merged


@requires_postgres
def test_get_item_timeline_returns_the_review_verdict_and_its_evidence_on_the_reviewing_stay(
    tmp_path: pathlib.Path,
) -> None:
    """getItemTimeline returns the review verdict and its evidence on the reviewing stay."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            needs = ["secret:MODEL_API_KEY", "service:cluster-api"]
            assert w.admit("ITEM-1", needs=needs, title="Count to ten").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: all_merged(w, 1), "ITEM-1 merged")
            finally:
                await service.kill()
            (left,) = [
                e for e in w.timeline("ITEM-1") if e["facts"].get("from_state") == "reviewing"
            ][:1]
            detail = left["facts"]["detail"]
            assert detail["verdict"] == "approve"
            assert detail["checked"] and detail["evidence"]
            assert detail["worker_output"] is True
            read = w.api.ws("GET", "/items/ITEM-1", "viewer")
            assert read.status == 200

    asyncio.run(scenario())
