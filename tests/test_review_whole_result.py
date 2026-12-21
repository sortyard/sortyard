"""Every finding of a review reaches the fix, at any count (the lead, 12-08 10:52 AM ET).

A review's result rides in the pod's termination message, which holds a few kilobytes: past
that, findings were dropped (sortyard#267, then #274 cut texts first). Now the worker prints the
whole result to the Job's log, base64 so the kept log's mask leaves it whole, and the
termination message carries the packed result and the whole one's digest. The kernel reads the
whole result from the kept log; if it cannot, the item goes to a person, never to a merge on
part of the list. Our code runs real throughout: the worker entry point, the kernel service and
its log collector; Kubernetes and GitHub are the strict fakes.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Callable
from typing import Any

from sortyard.lane import worker as lane_worker
from sortyard.services import worker as entry
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

ENDED = {"merged", "escalated", "withdrawn"}


async def _run(
    tmp_path: pathlib.Path,
    check: Callable[[World, list[str]], None],
    drop_full_line: bool = False,
) -> None:
    actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": "review-many"}
    async with world(tmp_path, adopted=None, actions=actions) as w:  # the shipped table
        if drop_full_line:  # the whole result's line never reaches the log
            printed = w._printed

            def without(job: str, step: str, line: str) -> None:
                if not line.startswith(entry.FULL_MARKER):
                    printed(job, step, line)

            w._printed = without  # type: ignore[method-assign]
        admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
        assert admitted.status == 201, admitted.body
        service = Service(w)
        try:
            await drive(w, service, lambda: w.states().get("ITEM-1") in ENDED, "ITEM-1 ended")
        finally:
            await service.kill()
        check(w, w.path("ITEM-1"))


def test_the_kernel_and_the_worker_name_the_same_full_result_line() -> None:
    assert lane_worker.FULL_MARKER == entry.FULL_MARKER
    assert lane_worker.GROWTH_MARKER == entry.GROWTH_MARKER  # sy-scope-growth-record-not-hold


@requires_postgres
def test_a_review_with_sixty_findings_hands_the_fix_every_one(tmp_path: pathlib.Path) -> None:
    """60 findings of a few hundred characters each, two naming a credential: the fix's brief
    lists all 60 with their whole texts, none dropped, and the item merges after the fix."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        fixes = [b for b in w.ran if b["mode"] == "fix"]
        assert len(fixes) == 1
        runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
        (fixing,) = [r for r in runs if r["state"] == "fixing"]
        assert not fixing["detail"].get("dropped"), fixing["detail"].get("dropped")
        assert len(fixing["detail"]["findings"]) == 60
        text = json.dumps(fixes[0])  # the brief: its text and the findings it hands the fix
        for n in range(60):
            assert f"many-{n:02d}" in text, n  # every finding reached the fix's brief
        whole = ("this needs a change. " * 15).strip()
        assert text.count(whole) >= 60  # whole texts, not cut to fit

    asyncio.run(_run(tmp_path, check))


@requires_postgres
def test_a_whole_result_that_cannot_be_read_goes_to_a_person(tmp_path: pathlib.Path) -> None:
    """The whole result's line is not in the Job's log: the review gives result-unreadable with
    the cause, the item goes to a person, and no fix round runs on part of the list."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "escalated", path
        assert "fixing" not in path and "merged" not in path, path
        body = w.api.ws("GET", "/items/ITEM-1", "viewer").body
        assert body["stop"]["fired"]["outcome"] == "result-unreadable", body["stop"]
        # The cause is named on the review's run as it closed, a fault of the pipeline.
        # (Item reads withhold stored reasons, audit S1: the record is read where it is kept.)
        with w.connect() as conn:
            row = conn.execute(
                "SELECT detail FROM sortyard.item_run WHERE item_id = 'ITEM-1'"
                " AND state = 'reviewing'"
            ).fetchone()
        assert row is not None
        (kept,) = row
        assert "has no full-result line" in json.dumps(kept), kept
        assert "pipeline" in json.dumps(kept), kept

    asyncio.run(_run(tmp_path, check, drop_full_line=True))


def test_the_worker_prints_the_whole_result_and_names_its_digest() -> None:
    """The result `_verdict` gives carries the whole result for `main` to print; the line is
    base64 with no character a mask pattern needs, and decodes to the digest's JSON."""
    found = [
        {"key": f"k-{n}", "text": "token: abc " + "x" * 400, "kind": "other"} for n in range(40)
    ]
    result = entry._verdict(json.dumps({"verdict": "findings", "findings": found}), "a" * 40)
    assert isinstance(result, entry.Whole)
    whole = result.whole
    assert len(whole["findings"]) == 40 and result["full"]["findings"] == 40
    assert result["full"]["sha256"] == entry.full_digest(whole)
    line = entry.full_line(whole)
    assert set(line) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")
    from sortyard.redaction import masked

    assert masked(line) == line
    assert lane_worker._unpacked(line) == entry.canonical(whole)
    assert len(json.dumps(result).encode()) <= entry.RESULT_BUDGET
    # Texts are not cut to the message's 600 characters in the whole result, and a live
    # credential a finding quotes is masked before it is encoded (the kept log never holds it).
    long = [{"key": "long", "text": "y" * 5000 + " ghp_" + "a" * 36, "kind": "other"}]
    one = entry._verdict(json.dumps({"verdict": "findings", "findings": long}), "a" * 40)
    assert isinstance(one, entry.Whole) and len(one["findings"][0]["text"]) <= entry.TEXT_LIMIT
    (kept,) = one.whole["findings"]
    assert kept["text"].startswith("y" * 5000) and "ghp_" not in kept["text"]
    # A short review that was not cut carries no whole result, and is read as before.
    short = entry._verdict(json.dumps({"verdict": "findings", "findings": found[:1]}), "a" * 40)
    assert not isinstance(short, entry.Whole) and "full" not in short


def test_a_result_that_names_a_malformed_whole_one_is_unreadable() -> None:
    """Only a result with no `full` at all is read as it is: a `full` that is not a well-formed
    digest goes to a person like a whole result that cannot be read."""
    from sortyard.kernel.item import RESULT_UNREADABLE
    from sortyard.lane.worker import Launcher

    reply = {"outcome": "findings", "detail": {"head": "a" * 40, "findings": [{"key": "k"}]}}
    stay = {"tenant": "t", "item": "i", "dispatch": 1, "state": "reviewing",
            "detail": {"outcomes": ["findings", RESULT_UNREADABLE]}}  # fmt: skip
    bare: Any = _Bare()
    seen = Launcher._whole(bare, stay, "job", json.dumps({**reply, "full": None}), reply)
    assert seen["outcome"] == RESULT_UNREADABLE
    assert "well-formed digest" in seen["detail"]["reason"]
    plain = Launcher._whole(bare, stay, "job", json.dumps(reply), reply)
    assert plain is reply


class _Bare:
    """The parts of a lane worker `_whole` reads: no log, a clock."""

    _full_log = None

    @staticmethod
    def _clock() -> float:
        return 0.0
