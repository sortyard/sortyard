"""sy-review-findings-filed: the review findings an item merged with open are filed in the backlog.

Under the I118 rule an item merges with findings open: an earlier finding the review of its
fix's diff re-raised (the `fix_diff` record's `unanswered`, sortyard#261) and findings a review
noticed outside its scope (plan item X1). They were only recorded on the item, so nobody picked
them up. Now the kernel service files each as one open entry of the item's project's backlog,
linked to the item and its pull request, admittable as it is, idempotent on (item, finding),
and a filing that cannot be made when the item merges is made by a later pass.

The user flow: an item runs through the real kernel service on the strict fakes until it is
merged; then GET /projects/{p}/backlog lists the entries, and POST /backlog/{id}/admit admits
one.
"""

from __future__ import annotations

import asyncio
import pathlib
from collections.abc import Callable
from typing import Any

from sortyard.lane.github import branch_of
from sortyard.services import kernel
from tests.pg import requires_postgres
from tests.runtime_harness import REPO, Service, World, drive, world

ENDED = {"merged", "escalated", "withdrawn"}


def _entries(w: World, state: str | None = None) -> list[dict[str, Any]]:
    query = f"?state={state}" if state else ""
    reply = w.api.ws("GET", f"/projects/proj-a/backlog{query}", "viewer")
    assert reply.status == 200, reply.body
    return [e for e in reply.body["items"] if e["source"].startswith("finding:")]


async def _merged(w: World, item: str) -> None:
    admitted = w.admit(item, needs=["secret:MODEL_API_KEY"], title="Add feature")
    assert admitted.status == 201, admitted.body
    service = Service(w)
    try:
        await drive(w, service, lambda: w.states().get(item) in ENDED, f"{item} ended")
    finally:
        await service.kill()
    assert w.states()[item] == "merged", w.path(item)


async def _restart_until(w: World, done: Callable[[], bool], what: str) -> None:
    """Start the kernel service again (a restart) and give its loops time to pass once."""
    service = Service(w)
    try:
        for _ in range(200):
            if done():
                break
            await asyncio.sleep(0.05)
        assert done(), what
    finally:
        await service.kill()


def _actions(review: str) -> dict[str, str]:
    return {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": review}


@requires_postgres
def test_an_unanswered_fix_diff_finding_is_filed_once_and_can_be_admitted(
    tmp_path: pathlib.Path,
) -> None:
    """CASES 1, 3 (recorded both ways: one entry), 4 and 7."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=_actions("review-reraise")) as w:
            await _merged(w, "ITEM-1")
            # The kernel service, started again, files it with its own loop.
            await _restart_until(w, lambda: len(_entries(w)) >= 1, "the finding filed")
            (entry,) = _entries(w)
            pull = w.repo.pull_of(branch_of("ITEM-1"))
            assert entry["project_id"] == "proj-a" and entry["state"] == "open"
            assert entry["source"] == "finding:ITEM-1:keep-me"
            assert (entry["lane"], entry["repository"], entry["base"]) == (
                "walwarden",
                REPO,
                "main",
            )
            spec = entry["spec"]
            assert "Something more to change at" in spec["outcome"]  # its full text
            assert "Kind: " in spec["outcome"]  # as recorded: none here
            finding = spec["finding"]
            assert finding["item_id"] == "ITEM-1"
            assert finding["pull_request"].endswith(f"/{REPO}/pull/{pull.number}")
            assert finding["key"] == "keep-me" and finding["recorded"] == "unanswered"
            # CASE 4: again, a fresh filer (as after a restart), and a restarted service.
            filer = kernel.finding_filer(w.settings())
            assert await asyncio.to_thread(filer.run_pass) == 0
            assert await asyncio.to_thread(kernel.finding_filer(w.settings()).run_pass) == 0
            await _restart_until(w, lambda: True, "restarted")
            assert [e["id"] for e in _entries(w)] == [entry["id"]]
            # CASE 7: admitted like any other entry.
            admitted = w.api.ws("POST", f"/backlog/{entry['id']}/admit", "operator", {})
            assert admitted.status == 201, admitted.body
            assert admitted.body["entry"]["state"] == "admitted"
            assert admitted.body["item"]["id"] == entry["id"]
            assert await asyncio.to_thread(filer.run_pass) == 0
            assert len(_entries(w)) == 1

    asyncio.run(scenario())


@requires_postgres
def test_findings_noticed_outside_the_scope_are_each_one_entry(tmp_path: pathlib.Path) -> None:
    """CASES 2 and 3 (two different findings: two entries)."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=_actions("review-outside")) as w:
            await _merged(w, "ITEM-1")
            filer = kernel.finding_filer(w.settings())
            await asyncio.to_thread(filer.run_pass)
            entries = {e["source"]: e for e in _entries(w)}
            assert set(entries) == {"finding:ITEM-1:infra-timeout", "finding:ITEM-1:infra-tag"}
            timeout = entries["finding:ITEM-1:infra-timeout"]["spec"]
            assert "The ingress timeout is too short." in timeout["outcome"]
            assert "ingress.tf" in timeout["outcome"] and "walwarden/infra" in timeout["outcome"]
            anchor = {"repository": "walwarden/infra", "file": "ingress.tf"}
            assert timeout["finding"]["anchor"] == anchor
            assert timeout["finding"]["recorded"] == "noticed"
            assert all(e["spec"]["finding"]["pull_request"] for e in entries.values())
            assert await asyncio.to_thread(filer.run_pass) == 0
            assert len(_entries(w)) == 2

    asyncio.run(scenario())


@requires_postgres
def test_a_failed_filing_is_made_by_a_later_pass_and_the_merge_is_unaffected(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 5: the backlog refuses every write while the item merges (injected)."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=_actions("review-reraise")) as w:
            with w.connect() as conn:
                conn.execute(
                    "CREATE FUNCTION sortyard.refuse_backlog() RETURNS trigger LANGUAGE plpgsql"
                    " AS $$ BEGIN RAISE EXCEPTION 'injected: the backlog refuses writes'; END $$"
                )
                conn.execute(
                    "CREATE TRIGGER refuse_backlog BEFORE INSERT ON sortyard.backlog_entry"
                    " FOR EACH ROW EXECUTE FUNCTION sortyard.refuse_backlog()"
                )
            await _merged(w, "ITEM-1")  # merged all the same
            filer = kernel.finding_filer(w.settings())
            assert await asyncio.to_thread(filer.run_pass) == 0
            assert _entries(w) == []
            with w.connect() as conn:
                conn.execute("DROP TRIGGER refuse_backlog ON sortyard.backlog_entry")
            assert await asyncio.to_thread(filer.run_pass) == 1
            (entry,) = _entries(w)
            assert entry["source"] == "finding:ITEM-1:keep-me"

    asyncio.run(scenario())


@requires_postgres
def test_answered_findings_and_a_clean_merge_file_nothing(tmp_path: pathlib.Path) -> None:
    """CASE 6: every finding sent to the fix answered (the review of its diff approves)."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=_actions("review")) as w:
            await _merged(w, "ITEM-1")
            assert w.path("ITEM-1").count("fixing") == 1
            await asyncio.to_thread(kernel.finding_filer(w.settings()).run_pass)
            assert _entries(w) == []

    asyncio.run(scenario())


@requires_postgres
def test_a_withdrawn_item_with_findings_noticed_files_nothing(tmp_path: pathlib.Path) -> None:
    """CASE 6: withdrawn while its fix runs, with findings noticed outside its scope."""

    async def scenario() -> None:
        actions = _actions("review-outside-and-in")
        async with world(tmp_path, adopted=None, actions=actions) as w:
            w.env["SORTYARD_OBSERVER_INTERVAL_SECONDS"] = "3600"
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            w.held.add("ITEM-1:fix")
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("ITEM-1") == "fixing", "fixing")
                body = {"answer": "withdraw", "reason": "not wanted"}
                assert w.api.ws("POST", "/items/ITEM-1/requests", "operator", body).status == 202
                await drive(
                    w, service, lambda: w.states().get("ITEM-1") == "withdrawn", "withdrawn"
                )
            finally:
                await service.kill()
            with w.connect() as conn:
                row = conn.execute(
                    "SELECT count(*) FROM sortyard.item_run WHERE item_id = 'ITEM-1'"
                    " AND detail @? 'strict $.noticed[0]'"
                ).fetchone()
            assert row is not None and row[0] >= 1  # recorded on the item
            await asyncio.to_thread(kernel.finding_filer(w.settings()).run_pass)
            assert _entries(w) == []

    asyncio.run(scenario())
