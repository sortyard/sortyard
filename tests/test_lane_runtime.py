"""Acceptance (SY-V3-LANE-RUNTIME): one service takes an item from admitted to merged with no
hand action.

Ours, all real: the API service admits over HTTP, the kernel service runs as its console script
does (`sortyard.services.kernel.serve`, built from environment settings), the engine is its
development server, the ledger a fresh Postgres. Outside: the GitHub fake and the Kubernetes
fake over real HTTP, each held to its published schema; the Jobs the launcher creates are run
by the real `sortyard-worker` entry point against a git remote on disk (tests/runtime_harness.py).

"No hand action" here means: a test admits items, lets the outside world do its part (pods
run, CI reports) and lets the observer loop pass. It sends no outcome and moves no item. The
one exception is named where it happens: a capability-gap item is closed by the test, which
stands in for the resolver's own workflow (a gap item is not yet a work item on a lane).

No test waits a fixed time: each drives passes until the projection shows what it waits for.
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import pathlib
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import pytest

from sortyard.engine import Engine
from sortyard.kernel import drain, preflight
from sortyard.kernel.item import workflow_id
from sortyard.kernel.preflight import close_gap
from sortyard.kernel.states import shipped
from sortyard.kernel.store import Items, ItemSpec, PgGapRegistry
from sortyard.lane import runtime
from sortyard.lane.github import GitHubError, branch_of
from sortyard.lane.jobs import BRIEF_KEY, ITEM_LABEL
from sortyard.lane.runtime import ensure_pull
from sortyard.lane.worker import item_label
from sortyard.services import kernel
from sortyard.services.check_output import CheckOutput
from tests.api_harness import ITEM, WS
from tests.fake_github import APP_ID, KEY, PEM, FakeGitHub, FakePull, Seen, serving
from tests.kernel_harness import until
from tests.pg import requires_postgres
from tests.runtime_harness import OTHER_REPO, REPO, Service, World, drive, world
from tests.verify_table import verify_table
from tests.worker_harness import agent_command

HAPPY = ["admitted", "preflight", "building", "checking", "reviewing", "merging", "merged"]
# The shipped table plans the item before it takes a slot (G3): planning replaced preflight.
PLANNED = ["planning", "admitted", "building", "checking", "reviewing", "merging", "merged"]


def all_merged(w: World, count: int) -> bool:
    states = w.states()
    return len(states) == count and set(states.values()) == {"merged"}


def job_creates(w: World) -> list[str]:
    """The name of every Job the cluster accepted, in order."""
    return [
        exchange.response["metadata"]["name"]
        for exchange in w.cluster.exchanges
        if exchange.method == "POST" and exchange.path.endswith("/jobs") and exchange.status == 201
    ]


def stays(w: World) -> dict[str, dict[str, Any]]:
    """The open stays, read as a new process would read them."""
    return {stay["item"]: stay for stay in Items(w.connect).open_stays()}


@requires_postgres
def test_one_item_goes_admitted_to_merged_with_no_hand_action(tmp_path: pathlib.Path) -> None:
    """One item goes admitted to merged through the real engine, the real ledger and the GitHub
    and jobs fakes with no hand action."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:  # the shipped default (SY-DEC-043)
            needs = ["secret:MODEL_API_KEY", "service:cluster-api"]
            admitted = w.admit("ITEM-1", needs=needs, title="Count to ten")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: all_merged(w, 1), "ITEM-1 merged")
            finally:
                await service.kill()
            assert w.path("ITEM-1") == PLANNED
            # Planning exercised every need before the slot and the build: the lane's defaults, the
            # item's repository and the two it listed, each with a recorded result.
            probes = Items(w.connect).probe_results(WS, "ITEM-1")
            assert {probe.need for probe in probes} == {
                "worker-image",
                "runner-pool",
                f"repository:{REPO}",
                *needs,
            }
            assert all(probe.passed for probe in probes)
            # One Job per dispatch: the build, then the review. Nothing else was launched.
            assert [brief["mode"] for brief in w.ran] == ["build", "review"]
            # I123: the build runs no proof of the worker's; the evidence is CI.
            assert "proof" not in w.ran[0] and "proof_run" not in w.ran[0]
            assert len(job_creates(w)) == 2
            # The runtime opened the pull request, once, with the item's title and a body
            # naming the item, and it was merged once at the commit the review read.
            (pull,) = w.repo.pulls
            (opened,) = w.fake.seen("pulls/create")
            assert opened.body["title"] == "Count to ten" and "ITEM-1" in opened.body["body"]
            assert (opened.body["head"], opened.body["base"]) == (w.branch("ITEM-1"), "main")
            # (The owner and a pass of the observer may both ask GitHub to merge; GitHub
            # carries out one, and every ask names the reviewed head.)
            assert pull.merged and pull.merges == 1
            assert {asked.body["sha"] for asked in w.fake.seen("pulls/merge")} == {pull.head}
            # Nothing is left open, and the item's lane slot is free again.
            assert stays(w) == {}

    asyncio.run(scenario())


@requires_postgres
def test_ten_items_in_a_row_go_admitted_to_merged(tmp_path: pathlib.Path) -> None:
    """Ten items in a row go admitted to merged, including one fix round and one capability gap
    that closes."""
    items = [f"ITEM-{number}" for number in range(1, 11)]

    async def scenario() -> None:
        async with world(tmp_path) as w:
            # ITEM-3 is red until its fix runs, a branch updated from main included: one fix
            # round, whichever items merged meanwhile (SORTYARD-269).
            w.red_once = {"ITEM-3"}
            # ITEM-5 needs a repository the lane declares and GitHub does not have yet.
            needs = {"ITEM-5": [f"repository:{OTHER_REPO}"]}
            # Ten at once, on a lane with two slots.
            with ThreadPoolExecutor(10) as pool:
                replies = list(
                    pool.map(lambda item: w.admit(item, needs=needs.get(item, [])), items)
                )
            assert [reply.status for reply in replies] == [201] * 10
            gaps = PgGapRegistry(w.connect)
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states()["ITEM-5"] == "waiting", "ITEM-5 waiting")
                (gap,) = gaps.for_item(WS, "ITEM-5")
                assert (gap.need, gap.resolver, gap.open) == (
                    f"repository:{OTHER_REPO}",
                    "platform",
                    True,
                )
                # The resolver's part, done here by hand: the repository appears, and the gap
                # item is closed. `close_gap` is what the resolver's workflow will call.
                w.fake.repo(OTHER_REPO)
                await close_gap(w.engine, gaps, gap.id)
                await drive(w, service, lambda: all_merged(w, 10), "ten items merged")
            finally:
                await service.kill()

            paths = {item: w.path(item) for item in items}
            fix = [*HAPPY[:4], "fixing", "checking", *HAPPY[4:]]
            gap_path = ["admitted", "preflight", "waiting", *HAPPY[1:]]
            assert paths == {**dict.fromkeys(items, HAPPY), "ITEM-3": fix, "ITEM-5": gap_path}
            # The fix Job was told the finding, and started from the branch the build pushed.
            (fixed,) = [brief for brief in w.ran if brief["mode"] == "fix"]
            assert fixed["item"] == "ITEM-3" and "test" in fixed["finding"]["failed"]
            assert sorted(brief["mode"] for brief in w.ran) == sorted(
                ["build"] * 10 + ["review"] * 10 + ["fix"]
            )
            # Every item has one pull request, merged once.
            assert sorted(pull.branch for pull in w.repo.pulls) == sorted(map(w.branch, items))
            assert all(pull.merged and pull.merges == 1 for pull in w.repo.pulls)
            # No item was dispatched while two others held the lane's slots. Read from the
            # ledger: walk every transition in order, counting the items in work.
            with w.connect() as conn:
                moves = conn.execute(
                    "SELECT object_id, doc -> 'transition' ->> 'from', doc -> 'transition' ->> 'to'"
                    " FROM sortyard.event WHERE object_kind = 'item' AND object_id <> 'item-1'"
                    " ORDER BY seq"
                ).fetchall()
            # A slot is held from dispatch until merged, ITEM-5's wait included.
            holding: set[str] = set()
            dispatched: list[str] = []
            for item, left, entered in moves:
                if left == "admitted":
                    assert len(holding) < 2, f"{item} dispatched beside {sorted(holding)}"
                    dispatched.append(item)
                    holding.add(item)
                if entered == "merged":
                    holding.discard(item)
            assert sorted(dispatched) == sorted(items)

    asyncio.run(scenario())


@requires_postgres
def test_a_fix_after_the_review_is_reviewed_for_its_diff_before_it_merges(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trust T2, end to end on the shipped table: the review finds what is missing, the fix
    commits it, the checks pass; the merge adapter reads from the item's record that the head is
    not the commit the review saw, so the fix's diff goes to a review of its own (told the
    reviewed commit), and only the commit that review approved is merged."""
    monkeypatch.setenv("SORTYARD_MERGE_GATE_ROUTES", "true")  # the merge gate's routes (R9)

    async def scenario() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add fix.txt")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: all_merged(w, 1), "ITEM-1 merged")
            finally:
                await service.kill()
            assert w.path("ITEM-1") == [
                *PLANNED[:5],
                "fixing",
                "checking-after-fix",
                "reviewing",
                "merging",
                "merged",
            ]
            reviews = [brief for brief in w.ran if brief["mode"] == "review"]
            assert len(reviews) == 2
            runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
            first_verdict = next(r for r in runs if r["from_state"] == "reviewing")
            built_head = first_verdict["detail"]["head"]
            fix_head = next(r for r in runs if r["state"] == "checking-after-fix")["detail"]["head"]
            assert built_head != fix_head
            # The second review was told the commit the first one saw, and to review the diff.
            assert reviews[1]["since"] == built_head
            assert f"git diff {built_head} HEAD" in reviews[1]["text"]
            assert "since" not in reviews[0]
            # The merge recorded the commit its review saw: the fix's head, not the build's.
            merged = next(r for r in runs if r["state"] == "merged")
            assert merged["detail"]["reviewed"] == fix_head
            (pull,) = w.repo.pulls
            assert pull.merged and pull.merges == 1

    asyncio.run(scenario())


@requires_postgres
@pytest.mark.parametrize(
    "fixed_after_review", [False, True], ids=["approved", "fixed-after-review"]
)
def test_person_owned_merge_observes_the_externally_merged_checked_head(
    tmp_path: pathlib.Path,
    fixed_after_review: bool,
) -> None:
    merging = """[states.merging]
owner = "person"
limit = { by = "need", otherwise = "24h" }
default = { to = "decision", action = "unanswered" }
reason = "person-must-answer"
next = { merged = "merged" }"""
    text = shipped().text
    begin = text.index("[states.merging]")
    end = text.index("\n\n", begin)
    adopted = text[:begin] + merging + text[end:]
    actions = (
        {"build": "commit:feature.txt", "fix": "commit:fix.txt"} if fixed_after_review else None
    )

    async def scenario() -> None:
        async with world(tmp_path, adopted=adopted, actions=actions) as w:
            assert w.admit("MANUAL", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states()["MANUAL"] == "merging", "manual hold")
                assert stays(w)["MANUAL"]["owner"] == "person"
                (pull,) = w.repo.pulls
                await service.run_pass()
                assert pull.open and not pull.merged
                assert not w.fake.seen("pulls/merge") and not w.fake.seen("pulls/update")
                pull.open = False
                pull.merged = True  # the fake provider observes the operator's GitHub merge
                pull.merge_sha = w.fake.commit(w.repo, [w.repo.refs["refs/heads/main"]])
                await service.run_pass()
                await drive(w, service, lambda: all_merged(w, 1), "observed external merge")
                await service.run_pass()
            finally:
                await service.kill()
            assert not w.fake.seen("pulls/merge") and not w.fake.seen("pulls/update")
            runs = w.api.ws("GET", "/items/MANUAL/runs", "viewer").body["items"]
            (merged,) = [run for run in runs if run["state"] == "merged"]
            assert merged["detail"] == {
                "head": pull.head,
                "pull": pull.number,
                "sha": pull.merge_sha,
                "source": "external",
            }
            assert len(w.fake.seen("pulls/create")) == 1
            assert [brief["mode"] for brief in w.ran] == (
                ["build", "review", "fix"] if fixed_after_review else ["build", "review"]
            )
            assert stays(w) == {}

    asyncio.run(scenario())


@requires_postgres
def test_the_service_is_stopped_mid_build_and_mid_check_and_every_item_still_merges(
    tmp_path: pathlib.Path,
) -> None:
    """The service is stopped mid-build and mid-check and every item still merges after it
    restarts."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            for item in ("A", "B", "C"):
                assert w.admit(item).status == 201
            # A's build pod does not finish and CI does not report: A stays mid-build, B
            # mid-check, C queued behind the lane's two slots.
            w.held, w.ci_held = {"A"}, True
            first = Service(w)
            await drive(
                w,
                first,
                lambda: w.states() == {"A": "building", "B": "checking", "C": "admitted"},
                "A building, B checking, C queued",
            )
            before = stays(w)
            await first.kill()
            # While the service is down the outside world carries on: A's pod finishes and
            # pushes, CI reports on B's head. No one is there to see either.
            w.held, w.ci_held = set(), False
            await w.turn()
            assert w.states() == {"A": "building", "B": "checking", "C": "admitted"}
            assert stays(w) == before  # the open stays are in Postgres, not in the service

            # A new service: new objects, the same database and the same engine server. It
            # is stopped once more, mid-merge: GitHub has not yet said whether C merges.
            second = Service(w)
            w.held = {"C:review"}
            await drive(w, second, lambda: w.states()["C"] == "reviewing", "C in review")
            w.repo.pull_of(w.branch("C")).computing = 10_000  # reads that answer "not yet"
            w.held = set()
            await drive(w, second, lambda: w.states()["C"] == "merging", "C merging")
            assert not w.repo.pull_of(w.branch("C")).merged
            await second.kill()
            w.repo.pull_of(w.branch("C")).computing = 0

            third = Service(w)
            try:
                await drive(w, third, lambda: all_merged(w, 3), "every item merged")
            finally:
                await third.kill()
            assert {item: w.path(item) for item in "ABC"} == dict.fromkeys("ABC", HAPPY)
            # Nothing was done twice for being interrupted: one Job per dispatch (a build
            # and a review each), one pull request each, each merged once.
            assert sorted(brief["item"] + ":" + brief["mode"] for brief in w.ran) == sorted(
                f"{item}:{mode}" for item in "ABC" for mode in ("build", "review")
            )
            assert len(job_creates(w)) == len(set(job_creates(w))) == 6
            assert len(w.fake.seen("pulls/create")) == 3
            assert all(pull.merged and pull.merges == 1 for pull in w.repo.pulls)

    asyncio.run(scenario())


def left_in_cluster(w: World, item: str) -> dict[str, list[str]]:
    """What the cluster still holds for the item: its Jobs, and the per-job secrets and briefs
    named after any Job the launcher ever created for it."""
    label = item_label(WS, item)
    made = {
        exchange.response["metadata"]["name"]
        for exchange in w.cluster.exchanges
        if exchange.method == "POST"
        and exchange.path.endswith("/jobs")
        and exchange.status == 201
        and exchange.response["metadata"]["labels"][ITEM_LABEL] == label
    }
    return {
        kind: sorted(made & set(w.cluster.names(kind))) for kind in ("job", "secret", "configmap")
    }


GONE: dict[str, list[str]] = {"job": [], "secret": [], "configmap": []}


@requires_postgres
def test_withdrawing_an_item_mid_build_deletes_its_job_and_per_job_secret_and_leaves_its_pull_request_open(  # noqa: E501
    tmp_path: pathlib.Path,
) -> None:
    """Withdrawing an item mid-build deletes its Job and per-job secret and records its pull
    request as left open. The cleanup needs no hand action and is finished by a restarted
    service."""

    def ask(w: World, item: str, role: str = "operator") -> Any:
        body = {"answer": "withdraw", "reason": "the lane moves back"}
        return w.api.ws("POST", f"/items/{item}/requests", role, body)

    def decided(w: World, item: str) -> list[tuple[str, str]]:
        found = [event["facts"].get("decision") for event in w.timeline(item)]
        return [(d["answer"], d["source"]) for d in found if d]

    async def scenario() -> None:
        async with world(tmp_path) as w:
            # W waits on a need: its repository is not on GitHub, so preflight opened a
            # capability-gap item. Withdrawn there, it stops waiting on the gap item, and the
            # record says its pull request could not be read instead of failing to end.
            assert w.admit("W", repository=OTHER_REPO).status == 201
            service = Service(w)
            await drive(w, service, lambda: w.states() == {"W": "waiting"}, "W waiting")
            (gap,) = PgGapRegistry(w.connect).all()
            assert gap.open and gap.items == ("W",)
            assert ask(w, "W").status == 202
            await drive(w, service, lambda: w.states() == {"W": "withdrawn"}, "W withdrawn")
            await until(
                lambda: asyncio.to_thread(PgGapRegistry(w.connect).all),
                lambda gaps: gaps[0].items == (),
                "W unlinked from the gap item",
            )
            await service.kill()
            waited = w.api.ws("GET", "/items/W", "viewer").body["detail"]["left_open"]
            assert (waited["repository"], waited["branch"]) == (OTHER_REPO, w.branch("W"))
            assert isinstance(waited["pull_request"], str) and "404" in waited["pull_request"]
            assert (waited["pull_state"], waited["pull_number"]) == ("not read", None)

            for item in ("A", "B"):
                assert w.admit(item).status == 201
            # Two slots. A stays mid-build (its first Job runs and does not finish). B's
            # first head fails the check and its fix Job does not finish: B is mid-build of
            # its fix, with a pull request open. Then C and D are admitted, and queue.
            w.held, w.red_once = {"A", "B:fix"}, {"B"}
            service = Service(w)
            parked = {"W": "withdrawn", "A": "building", "B": "fixing"}
            await drive(
                w,
                service,
                lambda: (
                    w.states() == parked
                    # Each has its one Job, with the secret and the brief made after it.
                    and all(map(len, left_in_cluster(w, "A").values()))
                    and all(len(names) == 1 for names in left_in_cluster(w, "B").values())
                ),
                "A mid-build, B mid-fix",
            )
            assert w.admit("C").status == 201
            assert w.admit("D", blocked_by=["A"]).status == 201
            parked.update(C="admitted", D="admitted")
            await drive(w, service, lambda: w.states() == parked, "C and D queued")
            running = {item: left_in_cluster(w, item) for item in "AB"}
            assert all(len(names) == 1 for held in running.values() for names in held.values())
            pull = w.repo.pull_of(w.branch("B"))
            assert pull.open and len(w.repo.pulls) == 1

            # A request the policy does not grant (resume): on a table that lists no answers
            # (D3 refuses it on one that does) it is decided by the table's default, and A's
            # build carries on untouched.
            body = {"answer": "resume", "reason": "the lane moves back"}
            assert w.api.ws("POST", "/items/A/requests", "operator", body).status == 202
            await drive(w, service, lambda: len(decided(w, "A")) == 1, "the resume request")
            assert decided(w, "A") == [("resume", "table")]
            await drive(w, service, lambda: w.states()["A"] == "building", "A building again")
            assert left_in_cluster(w, "A") == running["A"]
            assert ask(w, "A", "viewer").status == 403

            # An operator asks. A is withdrawn: its Job, its per-job secret and its brief
            # are deleted by the service itself, and its slot goes to C.
            assert ask(w, "A").status == 202
            await drive(
                w,
                service,
                lambda: w.states()["A"] == "withdrawn" and left_in_cluster(w, "A") == GONE,
                "A withdrawn and cleaned up",
            )
            assert decided(w, "A")[-1] == ("withdraw", "policy")

            # B is withdrawn while the cluster refuses to delete Jobs, and the service is
            # stopped before the cleanup can finish.
            stale = stays(w)["B"]  # what a pass that started before the withdrawal read
            w.cluster.refuse[("DELETE", "job")] = 500
            assert ask(w, "B").status == 202
            await drive(w, service, lambda: w.states()["B"] == "withdrawn", "B withdrawn")
            await until(
                lambda: asyncio.sleep(0, w.cluster.exchanges),
                lambda seen: any(e.method == "DELETE" and e.status == 500 for e in seen),
                "a refused delete",
            )
            await service.kill()
            assert left_in_cluster(w, "B")["job"] == running["B"]["job"]
            del w.cluster.refuse[("DELETE", "job")]
            # A new service finishes it: nothing was kept in the one that died.
            service = Service(w)
            try:
                await drive(w, service, lambda: left_in_cluster(w, "B") == GONE, "B cleaned up")
                # The outside world carries on, nothing held back. C takes the freed slot
                # and merges. Nothing drives A or B: no Job, no check, no merge.
                w.held = set()
                await drive(w, service, lambda: w.states()["C"] == "merged", "C merged")
                for _ in range(5):
                    await service.run_pass()
                    await w.turn()
                # Each workflow ends a moment after its last record, in a pass a worker runs: W's
                # last pass may have been left to the service killed above, and the engine hands
                # it to this one only after its timeout. Wait while a worker runs.
                for item in "ABCW":
                    await until(
                        lambda item=item: w.engine.recorded(workflow_id(WS, item)),  # type: ignore[misc]
                        lambda recorded: recorded.status == "completed",
                        f"the workflow of {item} ended",
                    )
            finally:
                await service.kill()
            ended = dict.fromkeys("ABW", "withdrawn")
            assert w.states() == {**ended, "C": "merged", "D": "admitted"}
            assert left_in_cluster(w, "A") == left_in_cluster(w, "B") == GONE
            # A look made now with the stay read before B was withdrawn does nothing: it
            # reaches neither the cluster nor GitHub.
            engine = await Engine.connect(w.target)
            quiet = (len(w.cluster.exchanges), len(w.fake.seen("pulls/create")))
            assert await kernel.assemble(w.settings()).observer(engine).look(stale) is None
            assert (len(w.cluster.exchanges), len(w.fake.seen("pulls/create"))) == quiet
            assert sorted(brief["item"] + ":" + brief["mode"] for brief in w.ran) == [
                "B:build",
                "C:build",
                "C:review",
            ]
            # B's pull request is not merged, and the record names it as read when B ended
            # (open). A had none. Closing it is the withdrawn-pull loop's
            # (tests/test_withdraw_closes_pull.py).
            assert not pull.merged and pull.merges == 0
            assert [p.branch for p in w.repo.pulls if p.merged] == [w.branch("C")]
            read = {item: w.api.ws("GET", f"/items/{item}", "viewer").body for item in "AB"}
            assert read["B"]["state"] == read["A"]["state"] == "withdrawn"
            assert read["B"]["detail"]["left_open"] == {
                "repository": REPO,
                "branch": w.branch("B"),
                "pull_request": pull.number,
                "pull_state": "open",
                "pull_number": pull.number,
                "merge_sha": None,
            }
            assert read["A"]["detail"]["left_open"]["pull_request"] is None
            assert read["A"]["detail"]["left_open"]["pull_state"] == "none"
            # Neither is recorded as merged: no transition of theirs has that lifecycle kind.
            for item in "AB":
                moves = [e for e in w.timeline(item) if e["transition"]["name"] != "admit"]
                kinds = [event["facts"]["lifecycle"]["kind"] for event in moves]
                assert "merged" not in kinds and kinds[-1] is None
                assert w.path(item)[-2:] == ["decision", "withdrawn"]
            # No stay of theirs is open for the observer; D, blocked by A, is still queued,
            # and the queue says what holds it.
            assert set(stays(w)) == {"D"}
            listed = w.api.ws("GET", "/projects/proj-a/queue", "viewer").body["items"]
            (row,) = [each for each in listed if each["id"] != ITEM]
            assert (row["id"], row["blocked_by"], row["ended_blockers"]) == (
                "D",
                ["A"],
                {"A": "withdrawn"},
            )
            # Withdrawing twice, or withdrawing a merged item, changes nothing: once the
            # engine has closed the workflow (above) the request is refused.
            before = {item: w.path(item) for item in "ABCD"}
            for item in "ABCW":
                again = ask(w, item)
                assert (again.status, again.body["reason_code"]) == (409, "no_workflow")
            assert {item: w.path(item) for item in "ABCD"} == before
            # The id is spent: admitting it again is refused, with the reason.
            refused = w.admit("A")
            assert refused.status == 422, refused.body
            assert [reason.split(":")[0] for reason in refused.body["reasons"]] == ["ended-item"]
            assert "withdrawn" in refused.body["reasons"][0]
            assert w.admit("C").status == 200  # a merged item admitted again: nothing, as before

    asyncio.run(scenario())


def withdraw(w: World, item: str) -> int:
    body = {"answer": "withdraw", "reason": "the lane moves back"}
    reply = w.api.ws("POST", f"/items/{item}/requests", "operator", body)
    return reply.status


def left_open(w: World, item: str) -> dict[str, Any]:
    """What getItem says the withdrawn item left, after checking that the ledger Event of the
    withdrawal says the same."""
    read = w.api.ws("GET", f"/items/{item}", "viewer").body
    ended = w.timeline(item)[-1]
    assert (read["state"], ended["transition"]["to"]) == ("withdrawn", "withdrawn")
    left: dict[str, Any] = read["detail"]["left_open"]
    assert ended["facts"]["left_open"] == left
    return left


@requires_postgres
def test_withdrawing_an_item_whose_pull_request_is_merged_records_it_as_merged_with_its_commit(
    tmp_path: pathlib.Path,
) -> None:
    """withdrawing an item whose pull request is merged records the pull request as merged with
    its commit; and the ledger event of a withdrawal carries the same left-open facts as getItem.
    A record step retried after its first attempt could not read the pull request stores what
    the later attempt read."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            # M and R are each mid-fix, each with its pull request open.
            w.held, w.red_once = {"M:fix", "R:fix"}, {"M", "R"}
            for item in ("M", "R"):
                assert w.admit(item).status == 201
            service = Service(w)
            try:
                # Launched, not only recorded: R's refused delete below must be its withdrawal's.
                await drive(w, service, lambda: fix_launched(w, "M", "R"), "M and R mid-fix")
                merged, kept = w.repo.pull_of(w.branch("M")), w.repo.pull_of(w.branch("R"))
                assert merged.open and kept.open

                # M's pull request is merged outside the kernel, then M is withdrawn.
                merged.open, merged.merged = False, True
                merged.merge_sha = w.fake.commit(w.repo, [w.repo.refs["refs/heads/main"]])
                assert withdraw(w, "M") == 202
                # Withdrawn is recorded before M's Jobs are deleted: wait for them to go too,
                # so the deletes refused below are R's, never M's cleanup still under way.
                await drive(
                    w,
                    service,
                    lambda: w.states()["M"] == "withdrawn" and left_in_cluster(w, "M") == GONE,
                    "M withdrawn and its Jobs deleted",
                )
                assert left_open(w, "M") == {
                    "repository": REPO,
                    "branch": w.branch("M"),
                    "pull_request": None,  # as before: M has no open pull request
                    "pull_state": "merged",
                    "pull_number": merged.number,
                    "merge_sha": merged.merge_sha,
                }

                # R is withdrawn while GitHub cannot be read and the cluster refuses to
                # delete Jobs: the first attempts of its record step fail. Nothing is
                # recorded yet, so no attempt's "not read" can stay behind.
                hidden = w.fake.repos.pop(REPO)
                w.cluster.refuse[("DELETE", "job")] = 500
                assert withdraw(w, "R") == 202
                await until(
                    lambda: asyncio.sleep(0, w.cluster.exchanges),
                    lambda seen: any(e.method == "DELETE" and e.status == 500 for e in seen),
                    "a refused delete",
                )
                assert w.states()["R"] == "decision"
                w.fake.repos[REPO] = hidden
                del w.cluster.refuse[("DELETE", "job")]
                # GitHub read, the record is made before the Jobs are deleted (as M's was):
                # wait for both, not for the state alone.
                await drive(
                    w,
                    service,
                    lambda: w.states()["R"] == "withdrawn" and left_in_cluster(w, "R") == GONE,
                    "R withdrawn and its Jobs deleted",
                )
            finally:
                await service.kill()
            assert left_open(w, "R") == {
                "repository": REPO,
                "branch": w.branch("R"),
                "pull_request": kept.number,
                "pull_state": "open",
                "pull_number": kept.number,
                "merge_sha": None,
            }
            assert left_in_cluster(w, "R") == left_in_cluster(w, "M") == GONE
            # Not merged by the kernel; closing R's is the withdrawn-pull loop's, recorded above
            # as open when R ended (tests/test_withdraw_closes_pull.py).
            assert not kept.merged and merged.merges == kept.merges == 0

    asyncio.run(scenario())


def slotted(w: World) -> set[str]:
    with w.connect() as conn:
        rows = conn.execute("SELECT item_id FROM sortyard.item_slot WHERE workspace_id = %s", [WS])
        return {row[0] for row in rows.fetchall()}


def fix_launched(w: World, *items: str) -> bool:
    """Each item is mid-fix with its fix Job launched, not only recorded as fixing: the launch
    deletes the item's earlier Jobs first, so a test that refuses deletes before the launch is
    done holds the launch (and the item, withdrawals included) in its retries instead."""
    if any(w.states().get(item) != "fixing" for item in items):
        return False
    briefs = []
    for name in w.cluster.names("configmap"):
        data = w.cluster.get("configmap", name).get("data") or {}
        if BRIEF_KEY in data:
            briefs.append(json.loads(data[BRIEF_KEY]))
    return all(any(b["item"] == item and b["mode"] == "fix" for b in briefs) for item in items)


@requires_postgres
def test_a_withdrawn_item_frees_its_slot_while_its_cleanup_is_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A withdrawn item whose Jobs the cluster refuses to delete ends and frees its lane slot,
    and its Jobs are deleted once the cluster allows it: when GitHub was read, even though its
    pull request changed between the attempts (the record is not made again); when GitHub
    cannot be read, once `UNREAD_FIRST_AFTER` has passed, with the pull request "not read"."""
    monkeypatch.setattr(runtime, "UNREAD_FIRST_AFTER", 3.0)

    async def scenario() -> None:
        async with world(tmp_path) as w:
            # M and R are each mid-fix and hold the lane's two slots; X waits for one.
            w.held, w.red_once = {"M:fix", "R:fix", "X"}, {"M", "R"}
            for item in ("M", "R"):
                assert w.admit(item).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: fix_launched(w, "M", "R"), "M and R mid-fix")
                assert w.admit("X").status == 201
                pull = w.repo.pull_of(w.branch("R"))

                # GitHub is read; the cluster refuses deletes. R ends, X takes its slot.
                w.cluster.refuse[("DELETE", "job")] = 403
                assert withdraw(w, "R") == 202
                await drive(w, service, lambda: "X" in slotted(w), "R withdrawn, X dispatched")
                assert w.states()["R"] == "withdrawn" and left_in_cluster(w, "R") != GONE
                # R's pull request merges before the cleanup is retried; deletes are allowed.
                pull.open, pull.merged = False, True
                pull.merge_sha = w.fake.commit(w.repo, [w.repo.refs["refs/heads/main"]])
                del w.cluster.refuse[("DELETE", "job")]
                await drive(w, service, lambda: left_in_cluster(w, "R") == GONE, "R cleaned")
                assert left_open(w, "R")["pull_state"] == "open"  # as read when it ended

                # GitHub cannot be read and deletes are refused, for longer than the bound.
                assert w.admit("Y").status == 201
                hidden = w.fake.repos.pop(REPO)
                w.cluster.refuse[("DELETE", "job")] = 403
                assert withdraw(w, "M") == 202
                await drive(w, service, lambda: "Y" in slotted(w), "M withdrawn, Y dispatched")
                assert w.states()["M"] == "withdrawn" and left_in_cluster(w, "M") != GONE
                assert left_open(w, "M")["pull_state"] == "not read"
                w.fake.repos[REPO] = hidden
                del w.cluster.refuse[("DELETE", "job")]
                await drive(w, service, lambda: left_in_cluster(w, "M") == GONE, "M cleaned")
                # must_allow (SY-V3-CLEANUP-ESCALATES): refused a few times, then done, inside
                # the limit: no escalation.
                assert escalations(w, "R") == escalations(w, "M") == []
            finally:
                await service.kill()

    asyncio.run(scenario())


def escalations(w: World, item: str) -> list[dict[str, Any]]:
    return [event for event in w.timeline(item) if event["transition"]["name"] == "escalation"]


def deletes(w: World, item: str) -> int:
    """How many DELETEs the cluster was asked for the item's Jobs, per-job secrets and briefs
    (each named after one of its Jobs, `job_name`)."""
    label = item_label(WS, item)
    return sum(
        exchange.method == "DELETE" and f"/sy-{label}-" in exchange.path
        for exchange in w.cluster.exchanges
    )


@requires_postgres
def test_a_job_delete_refused_past_the_limit_writes_one_escalation_event_and_frees_the_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """must_catch (SY-V3-CLEANUP-ESCALATES): a withdrawn item's Job delete that the cluster
    refuses (403) on every attempt is not retried forever with nothing in the ledger. The item
    ends and frees its slot at once; past `CLEANUP_ESCALATE_AFTER` its record step writes one
    escalation Event with the last error and stops, so the cluster is asked no more."""
    monkeypatch.setattr(runtime, "UNREAD_FIRST_AFTER", 1.0)
    monkeypatch.setattr(runtime, "CLEANUP_ESCALATE_AFTER", 2.0)

    async def scenario() -> None:
        async with world(tmp_path) as w:
            # R and M are mid-fix and hold the lane's two slots; X waits for one.
            w.held, w.red_once = {"R:fix", "M:fix", "X"}, {"R", "M"}
            for item in ("R", "M"):
                assert w.admit(item).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: fix_launched(w, "R", "M"), "R and M mid-fix")
                assert w.admit("X").status == 201
                w.cluster.refuse[("DELETE", "job")] = 403
                assert withdraw(w, "R") == 202
                await drive(w, service, lambda: "X" in slotted(w), "R withdrawn, X dispatched")
                await drive(w, service, lambda: bool(escalations(w, "R")), "R escalated")
                await until(
                    lambda: w.engine.recorded(workflow_id(WS, "R")),
                    lambda recorded: recorded.status == "completed",
                    "the workflow of R ended",
                )
                # Only R's. The cluster refuses every Job delete, M's too: each pass the observer
                # may delete the per-job secret of M's stay whose Job is not running. Those are
                # M's, not R's cleanup; counting them made this test fail now and then
                # (SORTYARD-264, SY-V3-CLEANUP-TEST-SCOPED).
                asked = deletes(w, "R")
                for _ in range(5):
                    await service.run_pass()
                    await w.turn()
                assert deletes(w, "R") == asked  # no longer retried
            finally:
                await service.kill()
            (escalated,) = escalations(w, "R")
            assert w.states()["R"] == "withdrawn" and left_in_cluster(w, "R") != GONE
            assert escalated["transition"] == {
                "name": "escalation",
                "from": "withdrawn",
                "to": "withdrawn",
            }
            assert "answered 403" in escalated["facts"]["job_cleanup_refused"]
            assert escalated["facts"]["jobs"] == item_label(WS, "R")
            assert w.timeline("R")[-2]["transition"]["to"] == "withdrawn"
            assert escalations(w, "M") == []

    asyncio.run(scenario())


def use_agents(w: World, build: str) -> None:
    """Configure the service's agent commands as `world` does, with `build` as the build's."""
    agents = {
        "build": agent_command(w.root, build, "build"),
        "fix": agent_command(w.root, "fix-or-stuck:repair.txt", "fix"),
        "review": agent_command(w.root, "review", "review"),
    }
    text = (w.root / "worker.toml").read_text().split("[agents]\n")[0]
    (w.root / "worker.toml").write_text(
        text + "[agents]\n" + "".join(f"{m} = {json.dumps(a)}\n" for m, a in agents.items())
    )


@requires_postgres
def test_a_lane_out_of_model_capacity_writes_one_escalation_and_its_items_merge_after_the_reset(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SY-V3-MODEL-CAPACITY-WAIT: both items of a lane meet the model account's limit in their
    builds. Each waits on model-capacity, not in a decision; one escalation Event is written for
    the lane's episode, naming the reset; once the wait passes each is built again and merges."""
    monkeypatch.setattr(preflight, "CAPACITY_MARGIN", 3)  # the reset passed: a 3 s wait
    reset = "2026-11-28T00:00:00+00:00"
    capacity = json.dumps({"capacity": {"reset": reset}})

    async def scenario() -> None:
        async with world(tmp_path) as w:
            use_agents(w, f"exit:75:{capacity}")
            for item in ("A", "B"):
                assert w.admit(item).status == 201
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: all("waiting" in w.path(item) for item in ("A", "B")),
                    "A and B waiting on model capacity",
                )
            finally:
                await service.kill()
            use_agents(w, "commit:fix.txt")  # the account has capacity again
            service = Service(w)
            try:
                await drive(w, service, lambda: all_merged(w, 2), "A and B merged")
            finally:
                await service.kill()
            (event,) = [*escalations(w, "A"), *escalations(w, "B")]
            assert event["transition"] == {"name": "escalation", "from": "waiting", "to": "waiting"}
            assert event["facts"]["need"] == "model-capacity"
            assert (event["facts"]["lane"], event["facts"]["reset"]) == ("walwarden", reset)
            for item in ("A", "B"):
                moves = [
                    e
                    for e in w.timeline(item)
                    if e["transition"]["name"] not in ("escalation", "admit")
                ]
                path = [e["transition"]["to"] for e in moves]
                assert path[:4] == ["admitted", "preflight", "building", "waiting"]
                assert path[-6:] == HAPPY[1:] and "decision" not in path
                for at, state in enumerate(path):
                    if state == "waiting":  # each wait came from a build and went to preflight
                        assert (path[at - 1], path[at + 1]) == ("building", "preflight")
                waits = [e for e in moves if e["transition"]["to"] == "waiting"]
                assert all(e["facts"]["outcome"] == "capacity" for e in waits)
                assert all(e["facts"]["lifecycle"]["kind"] == "readiness_hold" for e in waits)

    asyncio.run(scenario())


@requires_postgres
def test_a_decision_the_table_may_not_answer_writes_an_escalation_and_dispatches_no_more_jobs(
    tmp_path: pathlib.Path,
) -> None:
    """SY-V3-CHURN-BOUNDED and SY-DEC-034, end to end: an item whose check is red on every head
    is fixed, and the next fix, seeing in its history that the same finding came back after
    the first, answers stuck with its reason. The table never answers stuck itself, so the
    decision goes to a person: the item is escalated in the tracker, one escalation Event says
    what a person must answer (the fixer's reason among it), and no further Job is launched
    however long it waits. An operator's request is how it leaves."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.red_always = {"E"}
            assert w.admit("E").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states()["E"] == "escalated", "E escalated")
                await drive(w, service, lambda: bool(escalations(w, "E")), "the escalation Event")
                launched = len(job_creates(w))
                for _ in range(5):
                    await service.run_pass()
                    await w.turn()
                assert len(job_creates(w)) == launched  # no model call while a person decides
                queue = w.api.ws("GET", "/projects/proj-a/queue", "viewer").body["items"]
                (row,) = [row for row in queue if row["id"] == "E"]
                assert (row["id"], row["state"], row["owner"]) == ("E", "escalated", "person")
                assert row["reason"] == "person-must-answer"
                # A request the table answers resumes the same stay: no second escalation.
                body = {"answer": "resume", "reason": "red-main evidence: run 9"}
                assert w.api.ws("POST", "/items/E/requests", "operator", body).status == 202
                await drive(w, service, lambda: w.path("E").count("escalated") == 2, "resumed")
                assert len(escalations(w, "E")) == 1
                assert withdraw(w, "E") == 202
                await drive(w, service, lambda: w.states()["E"] == "withdrawn", "E withdrawn")
            finally:
                await service.kill()
            (escalated,) = escalations(w, "E")
            assert escalated["transition"] == {
                "name": "escalation",
                "from": "escalated",
                "to": "escalated",
            }
            facts = escalated["facts"]
            assert facts["person_must_answer"] is True and facts["need"] == "a-different-answer"
            question = facts["question"]
            assert (question["state"], question["cause"], question["outcome"]) == (
                "fixing",
                "outcome",
                "stuck",
            )
            # A stuck fixer's reason is what a worker wrote: withheld from the timeline as from
            # every item read (audit of 2026-12-07, S1: one redaction).
            assert "reason" not in question["detail"]
            answers = [
                (e["facts"]["decision"]["answer"], e["facts"]["decision"]["source"])
                for e in w.timeline("E")
                if e["transition"]["name"] == "decision"
            ]
            assert answers == [
                ("escalate", "escalation"),
                ("resume", "table"),
                ("withdraw", "policy"),
            ]
            assert [b["mode"] for b in w.ran] == ["build", "fix", "fix"]
            w.verify()

    asyncio.run(scenario())


def jobs_of(w: World, item: str) -> list[str]:
    """Every Job the cluster accepted for the item, in order."""
    return [
        exchange.response["metadata"]["name"]
        for exchange in w.cluster.exchanges
        if exchange.method == "POST"
        and exchange.path.endswith("/jobs")
        and exchange.status == 201
        and exchange.response["metadata"]["labels"][ITEM_LABEL] == item_label(WS, item)
    ]


def request(w: World, item: str, answer: str) -> int:
    body = {"answer": answer, "reason": "a person answers"}
    return w.api.ws("POST", f"/items/{item}/requests", "operator", body).status


@requires_postgres
def test_an_escalated_item_gives_its_slot_back_and_an_answer_waits_for_one(
    tmp_path: pathlib.Path,
) -> None:
    """must_catch (SY-V3-ESCALATION-FREES-SLOT): an escalated item still holding a lane slot
    after it entered escalated. On a lane of two slots, E escalates while H holds the other
    slot: E's slot goes at once to X, which was queued. An operator's recheck then sends E to
    the queue, where it waits, with no Job, until a slot is free again, and only then are its
    checks looked at."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.red_always, w.held = {"E"}, {"H", "X"}
            for item in ("E", "H"):
                assert w.admit(item).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: slotted(w) == {"E", "H"}, "E and H slotted")
                assert w.admit("X").status == 201
                await drive(w, service, lambda: w.states()["E"] == "escalated", "E escalated")
                # The scheduler writes a grant, and the item's workflow then records leaving the
                # queue: under load a pass can read a grant before that record (SORTYARD-269).
                # So H's dispatch is waited for too, not read the moment X's grant appears.
                await drive(
                    w,
                    service,
                    lambda: (
                        slotted(w) == {"H", "X"}
                        and w.states()["X"] != "admitted"
                        and w.states()["H"] == "building"
                    ),
                    "X takes E's slot and is dispatched, H building",
                )
                assert request(w, "E", "recheck") == 202
                await drive(w, service, lambda: w.states()["E"] == "admitted", "E queued again")
                jobs = jobs_of(w, "E")
                for _ in range(5):
                    await service.run_pass()
                    await w.turn()
                assert w.states()["E"] == "admitted" and "E" not in slotted(w)
                assert jobs_of(w, "E") == jobs  # nothing launched for it meanwhile
                w.held = set()  # H and X go on and merge; their slots come free
                await drive(w, service, lambda: "E" in slotted(w), "E slotted again")
                await drive(w, service, lambda: w.states()["E"] != "admitted", "E dispatched")
            finally:
                await service.kill()
            moves = [
                e for e in w.timeline("E") if e["transition"]["name"] not in ("escalation", "admit")
            ]
            path = [e["transition"]["to"] for e in moves]
            after = path[path.index("escalated") + 1 :]
            assert after[:3] == ["decision", "admitted", "checking"]
            assert len(escalations(w, "E")) == 1

    asyncio.run(scenario())


@requires_postgres
def test_gap_items_and_probe_results_survive_a_restart(tmp_path: pathlib.Path) -> None:
    """Gap items and probe results survive a restart."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            assert w.admit("G", needs=[f"repository:{OTHER_REPO}"]).status == 201
            first = Service(w)
            await drive(w, first, lambda: w.states()["G"] == "waiting", "G waiting on its gap")
            await first.kill()

            # Read by objects made after the service stopped: nothing of it is left but rows.
            gaps, items = PgGapRegistry(w.connect), Items(w.connect)
            (gap,) = gaps.for_item(WS, "G")
            assert (gap.lane, gap.need, gap.items, gap.open) == (
                "walwarden",
                f"repository:{OTHER_REPO}",
                ("G",),
                True,
            )
            assert gaps.get(gap.id) == gap
            failed = [probe for probe in items.probe_results(WS, "G") if not probe.passed]
            assert [(probe.need, probe.output) for probe in failed] == [(gap.need, gap.output)]
            assert gap.output  # the probe's output, for whoever resolves it

            # The resolver fixes the need and closes the gap item while the service is down,
            # and no one tells the item (the `closed` signal is the part that was lost).
            w.fake.repo(OTHER_REPO)
            assert not gaps.close(gap.id).open
            assert w.states()["G"] == "waiting"

            # The restarted service finds the wait, sees its gap item closed, and the item
            # goes back through preflight (which now passes) to merged.
            second = Service(w)
            try:
                await drive(w, second, lambda: all_merged(w, 1), "G merged")
            finally:
                await second.kill()
            assert w.path("G") == ["admitted", "preflight", "waiting", *HAPPY[1:]]
            results = Items(w.connect).probe_results(WS, "G")
            dispatches = sorted({probe.dispatch for probe in results})
            assert len(dispatches) == 2  # both preflights are on record
            again = [probe for probe in results if probe.dispatch == dispatches[1]]
            assert all(probe.passed for probe in again) and len(again) == 4
            assert [g.open for g in PgGapRegistry(w.connect).all()] == [False]

    asyncio.run(scenario())


@requires_postgres
def test_an_outcome_observed_for_an_earlier_stay_of_the_same_state_is_not_applied(
    tmp_path: pathlib.Path,
) -> None:
    """A look made with a stay read earlier sends that stay's dispatch number, so when the item
    is in a later stay of the same state the outcome is not applied."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            assert w.admit("S").status == 201
            w.red_once, w.ci_held = {"S"}, True
            identifier = workflow_id(WS, "S")
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states()["S"] == "checking", "S checking")
                stale = stays(w)["S"]  # what a slow pass, or another process, read
                # The check fails; the fix is pushed; S is in checking again, a later stay,
                # and CI has not reported on the new head.
                w.ci_held, w.held = False, {"S:fix"}
                await drive(w, service, lambda: w.states()["S"] == "fixing", "S fixing")
                w.ci_held, w.held = True, set()
                await drive(
                    w,
                    service,
                    lambda: w.path("S")[-3:] == ["checking", "fixing", "checking"],
                    "S checking again",
                )
                # The ci-adapter has had its own first look at the new stay, and found nothing.
                await until(
                    lambda: w.engine.recorded(identifier), lambda r: r.idle, "S waiting in checking"
                )
                current = stays(w)["S"]
                assert current["state"] == stale["state"] == "checking"
                assert current["dispatch"] > stale["dispatch"]
                # CI turns green on the new head. A second observer (another process's, built
                # from the same settings) now looks with the stay it read long ago: it finds
                # green and sends it, with the old dispatch number.
                w.ci_held = False
                await w.turn()
                engine = await Engine.connect(w.target)
                other = kernel.assemble(w.settings()).observer(engine)
                sent = len((await engine.recorded(identifier)).signals)
                assert await other.look(stale) == "green"
                await until(
                    lambda: engine.recorded(identifier),
                    lambda recorded: recorded.idle and len(recorded.signals) == sent + 1,
                    "the workflow has read the late outcome",
                )
                # Not applied: S is still in the same stay.
                assert stays(w)["S"] == current
                assert w.path("S")[-1] == "checking"
                # The same look with the stay as it is now is applied, as any pass would.
                assert await other.look(current) == "green"
                await drive(w, service, lambda: all_merged(w, 1), "S merged")
            finally:
                await service.kill()
            assert w.path("S") == [*HAPPY[:4], "fixing", "checking", *HAPPY[4:]]

    asyncio.run(scenario())


def test_the_pull_request_is_opened_with_a_token_github_lets_open_it() -> None:
    """The token `ensure_pull` mints is one GitHub opens a pull request with: GitHub refuses
    pull_requests:write alone ("not all refs are readable", SORTYARD-178), so it reads contents
    too. The minted permissions are checked as well, so that it asks for no more than finding
    and opening one needs."""
    fake = FakeGitHub(APP_ID, KEY.public_key())
    with serving(fake) as url:
        repo = fake.repo(REPO)
        fake.push(repo, branch_of("P"))
        spec = ItemSpec(WS, "P", "A pull request", "lane", REPO, "main", (), {"outcome": "x"})
        ensure_pull(CheckOutput(APP_ID, PEM, base_url=url), spec)
    (pull,) = repo.pulls
    assert (pull.title, pull.base, pull.branch) == ("A pull request", "main", "sortyard/P")
    assert [status for name, status, _ in fake.replies if name == "pulls/create"] == [201]
    (minted,) = [body for name, _, body in fake.replies if name.startswith("apps/create")]
    assert minted["permissions"] == {"pull_requests": "write", "contents": "read"}
    fake.verify()


@requires_postgres
def test_the_pull_request_of_an_item_is_opened_once_however_often_it_is_ensured(
    tmp_path: pathlib.Path,
) -> None:
    """Opening the pull request is safe to repeat and safe to race: one pull request per
    branch, and a closed one is replaced."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            assert w.admit("P", title="A pull request").status == 201
            port = CheckOutput(APP_ID, PEM, base_url=w.fake.url)
            spec = Items(w.connect).spec(WS, "P")
            # The admission's own branch, named for its sequence number (item.position).
            branch = branch_of("P", spec.admission)
            assert spec.admission is not None and branch == f"sy/P@a{spec.admission}"
            w.fake.push(w.repo, branch)
            ensure = functools.partial(ensure_pull, port, spec)
            with ThreadPoolExecutor(6) as pool:
                for done in [pool.submit(ensure) for _ in range(6)]:
                    done.result()
            ensure()
            (pull,) = w.repo.pulls
            assert (pull.title, pull.base, pull.branch) == ("A pull request", "main", branch)
            created = [status for name, status, _ in w.fake.replies if name == "pulls/create"]
            assert created.count(201) == 1  # the others were refused, and found it there
            # Closed without merging (someone closed it): the next ensure opens another.
            w.fake.close(w.repo, pull)
            ensure()
            assert [each.open for each in w.repo.pulls] == [False, True]
            # A branch that was never pushed cannot have one: the refusal is raised, not hidden.
            with pytest.raises(GitHubError) as refused:
                ensure_pull(port, replace(spec, item="NEVER-PUSHED"))
            assert refused.value.status == 422
            assert len(w.repo.pulls) == 2

    asyncio.run(scenario())


def _merged_pull(w: World, branch: str) -> FakePull:
    """An earlier admission's pull request on `branch`, merged."""
    head = w.fake.push(w.repo, branch)
    pull = FakePull(len(w.repo.pulls) + 1, branch, "main", "earlier", head, head, open=False)
    pull.merged, pull.merge_sha = True, head
    w.repo.pulls.append(pull)
    return pull


@requires_postgres
def test_an_item_that_has_pushed_keeps_exactly_the_branch_its_latest_push_record_names(
    tmp_path: pathlib.Path,
) -> None:
    """An item whose latest push record names a branch keeps exactly that one (a legacy
    `sortyard/P+2` too) for briefs and pull request lookups; one whose latest record names none
    (written before records named it) has no branch read from its own records, and none is
    guessed: not `sortyard/P`, whose earlier pull request merged, nor its admission's new name
    (`BranchUnknown`). An item that pushed nothing has its admission's own
    (sy-branch-reuse-after-merge)."""
    from sortyard.api import store
    from sortyard.credential_precedence import WORKER
    from sortyard.lane.github import BranchUnknown

    async def scenario() -> None:
        async with world(tmp_path) as w:
            assert w.admit("P", title="A pull request").status == 201
            items = Items(w.connect)
            fresh = items.spec(WS, "P")
            assert fresh.pushed is None
            assert branch_of("P", fresh.admission, fresh.pushed) == f"sy/P@a{fresh.admission}"

            def pushed(**after: Any) -> None:
                with w.connect() as conn:
                    store.record(
                        conn, WS, dict(WORKER), "item", "P", action="push",
                        transition="push", before=None, after={"head": "a" * 40, **after},
                        channel="system",
                    )  # fmt: skip

            _merged_pull(w, "sortyard/P")
            port = CheckOutput(APP_ID, PEM, base_url=w.fake.url)
            pushed()  # recorded before the upgrade: no branch named
            spec = items.spec(WS, "P")
            assert spec.pushed == ""
            with pytest.raises(BranchUnknown):
                branch_of("P", spec.admission, spec.pushed)
            with pytest.raises(BranchUnknown):
                ensure_pull(port, spec)  # the merged pull request on sortyard/P is not taken
            assert len(w.repo.pulls) == 1
            pushed(branch="sortyard/P+2")  # a later push names its branch: exactly that one
            spec = items.spec(WS, "P")
            assert spec.pushed == "sortyard/P+2"
            head = w.fake.push(w.repo, "sortyard/P+2")
            ensure_pull(port, spec)
            assert (w.repo.pulls[-1].branch, w.repo.pulls[-1].head) == ("sortyard/P+2", head)

    asyncio.run(scenario())


@requires_postgres
def test_an_active_admission_whose_push_record_names_no_branch_stops_for_a_person(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An item in checking whose latest push record names no branch (as one written by a
    worker from before records named it): the checking look guesses no branch, so it takes no
    earlier merged pull request on `sortyard/<item>` and opens none; the item stops with the
    reason 'branch of this admission unknown after upgrade', and every stay of checking it is
    given again (the decision's default resumes it once) stops the same way, until it is
    escalated to a person. Nothing is pushed or reset: its branch keeps its commits."""
    from sortyard.api import store
    from sortyard.credential_precedence import WORKER
    from sortyard.kernel.ledger import Ledger
    from sortyard.lane.github import BRANCH_UNKNOWN

    recorded: list[Any] = []
    record = Ledger.record

    def recording(self: Ledger, transition: Any, *more: Any, **named: Any) -> None:
        recorded.append(transition)  # the move as the item workflow gave it, with its reason
        record(self, transition, *more, **named)

    monkeypatch.setattr(Ledger, "record", recording)

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.ci_held = True
            assert w.admit("U").status == 201
            merged = _merged_pull(w, "sortyard/U")
            mine = w.branch("U")
            service = Service(w)
            try:

                def opened() -> bool:
                    return w.states()["U"] == "checking" and len(w.repo.pulls) == 2

                await drive(w, service, opened, "U in checking with its pull request")
                kept = w.repo.refs[f"refs/heads/{mine}"]
                with w.connect() as conn:
                    store.record(
                        conn, WS, dict(WORKER), "item", "U", action="push",
                        transition="push", before=None, after={"head": "b" * 40},
                        channel="system",
                    )  # fmt: skip
                await drive(w, service, lambda: w.states()["U"] == "escalated", "U escalates")
            finally:
                await service.kill()
            # Each stay of checking ends, by itself, with the reason; the decision's default
            # resumes it once (the stays are recorded once each, by sequence) before a person.
            said = {
                t["sequence"]: t["ended"]
                for t in recorded
                if t.get("item") == "U" and t.get("from_state") == "checking"
            }
            assert said and all(BRANCH_UNKNOWN in (why or "") for why in said.values()), said
            assert [p.branch for p in w.repo.pulls] == ["sortyard/U", mine]  # none more opened
            assert merged.merged and w.repo.refs[f"refs/heads/{mine}"] == kept

    asyncio.run(scenario())


def in_checking_with_its_pull_request(w: World, item: str) -> bool:
    return w.states()[item] == "checking" and bool(w.repo.pulls)


ENSURE_MINT = {"pull_requests": "write", "contents": "read"}  # what `ensure_pull` asks for


@requires_postgres
def test_a_pull_request_closed_unmerged_while_checking_is_reopened_or_answered_on_the_next_pass(
    tmp_path: pathlib.Path,
) -> None:
    """Acceptance (SY-V3-CLOSED-PULL): someone closes the item's pull request unmerged while it
    is in checking. The next pass of the observer opens one again for the branch, and the item
    merges from there, with no limit passed and no decision on the way."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.ci_held = True
            assert w.admit("C").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: in_checking_with_its_pull_request(w, "C"), "C")
                (closed,) = w.repo.pulls
                w.fake.close(w.repo, closed)
                await service.run_pass()  # one pass, and nothing outside moves meanwhile
                assert [(pull.open, pull.branch) for pull in w.repo.pulls] == [
                    (False, w.branch("C")),
                    (True, w.branch("C")),
                ]
                assert w.states()["C"] == "checking"
                w.ci_held = False
                await drive(w, service, lambda: all_merged(w, 1), "C merged")
            finally:
                await service.kill()
            assert w.path("C") == HAPPY
            assert [(pull.merged, pull.merges) for pull in w.repo.pulls] == [(False, 0), (True, 1)]
            w.verify()

    asyncio.run(scenario())


ENSURE_MINT = {"pull_requests": "write", "contents": "read"}  # what `ensure_pull` asks for


@requires_postgres
def test_a_closed_pull_request_that_a_person_reopens_meanwhile_is_not_opened_twice(
    tmp_path: pathlib.Path,
) -> None:
    """must_allow (SY-V3-CLOSED-PULL): the pass's look finds the pull request closed, and a
    person reopens it before `ensure_pull` reads the branch again. That read finds it open:
    no pull request is created, and the item merges the one the person reopened."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.ci_held = True
            assert w.admit("R").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: in_checking_with_its_pull_request(w, "R"), "R")
                (pull,) = w.repo.pulls
                w.fake.close(w.repo, pull)
                reopened: list[Seen] = []

                def person(request: Seen) -> None:
                    # Between the look (which read it closed) and `ensure_pull`'s own read:
                    # its token is minted after the look and before that read.
                    minting = request.operation == "apps/create-installation-access-token"
                    if minting and request.body.get("permissions") == ENSURE_MINT and not pull.open:
                        w.fake.reopen(w.repo, pull)
                        reopened.append(request)

                w.fake.arriving = person
                creates = len(w.fake.seen("pulls/create"))
                await service.run_pass()
                w.fake.arriving = None
                assert len(reopened) == 1  # the pass did go to open one, and found it reopened
                assert len(w.fake.seen("pulls/create")) == creates  # not even an attempt
                assert w.states()["R"] == "checking"
                w.ci_held = False
                await drive(w, service, lambda: all_merged(w, 1), "R merged")
            finally:
                await service.kill()
            assert w.path("R") == HAPPY
            assert w.repo.pulls == [pull] and pull.merged
            w.verify()

    asyncio.run(scenario())


@requires_postgres
def test_a_pull_request_closed_unmerged_again_after_it_was_opened_again_is_answered_with_a_finding(
    tmp_path: pathlib.Path,
) -> None:
    """must_catch (SY-V3-CLOSED-PULL), bounded: the kernel opens a closed pull request again
    once per branch. Closed again, the next pass opens no third one and answers checking `red`
    with the finding "pull request closed unmerged again"."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.ci_held, w.held = True, {"T:fix"}
            assert w.admit("T").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: in_checking_with_its_pull_request(w, "T"), "T")
                (first,) = w.repo.pulls
                w.fake.close(w.repo, first)
                await service.run_pass()  # one pass, and nothing outside moves meanwhile
                # Closed once: that pass opens one again for the branch, and the item stays in
                # checking, with no limit passed and no decision.
                first, second = w.repo.pulls
                assert second.open and (first.branch, second.branch) == (w.branch("T"),) * 2
                assert w.states()["T"] == "checking"
                w.fake.close(w.repo, second)
                await service.run_pass()
                await drive(w, service, lambda: w.states()["T"] == "fixing", "T fixing")
                assert stays(w)["T"]["detail"]["finding"] == "pull request closed unmerged again"
                assert [pull.open for pull in w.repo.pulls] == [False, False]  # no third
                assert (
                    len([s for n, s, _ in w.fake.replies if n == "pulls/create" and s == 201]) == 2
                )
            finally:
                await service.kill()
            assert w.path("T") == [*HAPPY[:4], "fixing"]
            w.verify()

    asyncio.run(scenario())


@requires_postgres
def test_a_pull_request_closed_unmerged_during_review_is_opened_again_when_merging_starts(
    tmp_path: pathlib.Path,
) -> None:
    """Closed while the review runs: merging, which used to answer `conflict` (a fix run with
    nothing to fix), opens it again as it starts and merges the reviewed head."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.held = {"M:review"}
            assert w.admit("M").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states()["M"] == "reviewing", "M reviewing")
                (closed,) = w.repo.pulls
                w.fake.close(w.repo, closed)
                w.held = set()
                await drive(w, service, lambda: all_merged(w, 1), "M merged")
            finally:
                await service.kill()
            assert w.path("M") == HAPPY
            assert [(pull.merged, pull.head) for pull in w.repo.pulls] == [
                (False, closed.head),
                (True, closed.head),
            ]
            w.verify()

    asyncio.run(scenario())


@requires_postgres
def test_a_pull_request_closed_unmerged_that_github_will_not_open_again_is_answered_with_a_finding(
    tmp_path: pathlib.Path,
) -> None:
    """must_catch (SY-V3-CLOSED-PULL): closed and its branch deleted, so GitHub refuses a new
    pull request (422). The next pass answers checking `red` with GitHub's refusal as the
    finding instead of waiting out the limit; the fix pushes the branch again, the pull request
    is opened with it, and the item merges."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.ci_held, w.held = True, {"G:fix"}
            assert w.admit("G").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: in_checking_with_its_pull_request(w, "G"), "G")
                (closed,) = w.repo.pulls
                w.fake.close(w.repo, closed, delete_branch=True)
                await service.run_pass()
                await drive(w, service, lambda: w.states()["G"] == "fixing", "G fixing")
                finding = stays(w)["G"]["detail"]["finding"]
                assert "422" in finding and "Validation Failed" in finding, finding
                w.ci_held, w.held = False, set()
                await drive(w, service, lambda: all_merged(w, 1), "G merged")
            finally:
                await service.kill()
            assert w.path("G") == [*HAPPY[:4], "fixing", "checking", *HAPPY[4:]]
            assert [(pull.open, pull.merged) for pull in w.repo.pulls] == [
                (False, False),
                (False, True),
            ]

    asyncio.run(scenario())


@requires_postgres
def test_the_console_script_is_killed_mid_build_and_a_new_process_merges_the_item(
    tmp_path: pathlib.Path,
) -> None:
    """`sortyard-kernel` as a process of its own: started on its environment, killed with
    SIGKILL while an item's build Job runs, and started again. The new process shares nothing
    with the dead one but the engine server and the database, and the item merges."""

    def launch(w: World, name: str) -> subprocess.Popen[bytes]:
        env = {**os.environ, **w.env, "SORTYARD_OBSERVER_INTERVAL_SECONDS": "0.05"}
        with (tmp_path / f"{name}.log").open("wb") as log:
            return subprocess.Popen(
                [sys.executable, "-m", "sortyard.services.kernel"], env=env, stdout=log, stderr=log
            )

    async def wait_for(w: World, process: subprocess.Popen[bytes], done: Any, what: str) -> None:
        """The outside world turns while the process looks by itself, until `done`."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 120
        while not done():
            assert process.poll() is None, f"sortyard-kernel exited with {process.returncode}"
            assert loop.time() < deadline, f"timed out waiting for {what}: {w.states()}"
            await w.turn()
            await asyncio.sleep(0.05)

    async def scenario() -> None:
        async with world(tmp_path) as w:
            assert w.admit("K").status == 201
            w.held = {"K"}
            first = launch(w, "first")
            second = None
            try:
                await wait_for(
                    w,
                    first,
                    lambda: w.states()["K"] == "building" and len(job_creates(w)) == 1,
                    "K building, its Job launched",
                )
                first.send_signal(signal.SIGKILL)
                assert await asyncio.to_thread(first.wait, 30) == -signal.SIGKILL
                # The pod finishes while no kernel runs.
                w.held = set()
                await w.turn()
                assert w.states()["K"] == "building"
                second = launch(w, "second")
                await wait_for(w, second, lambda: all_merged(w, 1), "K merged")
                # Asked to stop, the service stops cleanly.
                second.send_signal(signal.SIGTERM)
                assert await asyncio.to_thread(second.wait, 30) == 0
            finally:
                for process in (first, second):
                    if process is not None and process.poll() is None:
                        process.kill()
                        process.wait(30)
            assert w.path("K") == HAPPY
            assert [brief["mode"] for brief in w.ran] == ["build", "review"]
            assert len(job_creates(w)) == 2 and w.repo.pull_of(w.branch("K")).merges == 1

    asyncio.run(scenario())


def test_checking_at_its_limit_waits_on_github_actions_in_an_outage_and_resumes_when_it_is_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance (SY-DEP-OUTAGE-WAIT-CI-4): at a checking limit (the call the workflow makes
    with the cause limit-status) the provider's status is read. Not operational: the observation
    is dependency-unavailable, the table routes it to waiting on dependency:github-actions, and
    the wait polls the status and returns to checking when it is operational. Operational with
    no check run for the head: red, with a finding the fix brief answers with a push. A status
    that cannot be read is no answer: the limit does what it does without it. The ordinary
    polls never read the status. Nothing here writes to GitHub."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from sortyard.kernel.capabilities import Repository
    from sortyard.kernel.item import LIMIT_STATUS
    from sortyard.lane.github import DEPENDENCY, NO_RUN
    from sortyard.lane.runtime import build
    from sortyard.lane.worker import Work, WorkerConfig, brief
    from tests.test_lane_github import REPO as REPOSITORY
    from tests.test_lane_github import call
    from tests.test_lane_github import world as github_world

    table = verify_table()
    assert table.state("checking").next["dependency-unavailable"] == "waiting"
    assert table.state("waiting").next["operational"] == "checking"
    status: list[bool | None] = [None]
    reads: list[bool | None] = []

    def outage() -> bool | None:
        reads.append(status[0])
        return status[0]

    declared = Repository(REPOSITORY)
    lane: Any = SimpleNamespace(repositories={REPOSITORY: declared})
    spec = SimpleNamespace(
        tenant=WS,
        lane="l",
        repository=REPOSITORY,
        base="main",
        needs=(),
        spec={},
        item="ITEM-1",
        title="t",
        admission=None,
        pushed=None,
    )
    monkeypatch.setattr(
        runtime,
        "Items",
        lambda connect: SimpleNamespace(
            spec=lambda t, i: spec,
            record_probe=None,
            reviewed_head=None,
            reviewed_commit=None,
            stay_open=None,
            serial=None,
            holding_open=None,
        ),
    )
    with github_world() as w:
        built = build(
            connect=MagicMock(),
            lanes={"l": lane},
            github=w.port,
            jobs=MagicMock(),
            config=MagicMock(),
            probes={"runner-pool": MagicMock()},
            choose=MagicMock(),
            ci_outage=outage,
        )
        limit = {**call("checking"), "cause": LIMIT_STATUS}
        waiting = {**call("waiting"), "detail": {"need": DEPENDENCY}}
        pull = w.open()
        look, wait = built.looks[limit["owner"]], built.looks[waiting["owner"]]
        for unread in (None, True):  # not read, or an outage: nothing says it is up
            status[0] = unread
            assert wait(waiting) is None
            # The workflow's dispatch of the need owner is the same CI-aware wait: a gap item
            # linked earlier and closed does not send the item back to preflight.
            assert (
                built.owners[waiting["owner"]](
                    {**waiting, "detail": {"need": DEPENDENCY, "gaps": ["closed-gap"]}}
                )
                is None
            )
        status[0] = None  # unread at the limit: no outcome, as without the read
        assert look(limit) is None
        status[0] = True
        down = look(limit)
        assert down is not None and down["outcome"] == "dependency-unavailable"
        assert down["detail"]["need"] == DEPENDENCY
        status[0] = False  # operational and no check run for the head: red
        red = look(limit)
        assert red is not None and red["outcome"] == "red"
        assert red["detail"]["finding"] == NO_RUN + pull.head
        before = len(reads)
        for ordinary in (call("checking"), call("checking", action="rerun-checks")):
            status[0] = True  # the ordinary polls and the retry's dispatch never read it
            assert look(ordinary) is None
        assert len(reads) == before
        config = WorkerConfig(agents={m: ["agent"] for m in ("build", "fix", "review")})
        work = Work(lane, REPOSITORY, {}, "main")
        text = brief("fix", work, {**limit, "detail": red["detail"]}, config)["text"]
        assert "starts CI" in text and "empty commit" in text and NO_RUN + pull.head in text
        status[0] = False
        assert wait(waiting) == {"outcome": "operational", "detail": {}}
        w.fake.check(w.repo, pull.head, "test", None)
        # A head with a run in progress is not late (sy-checking-limit-from-history): answered
        # running, which a table with a `running` ceiling waits on and an older one ignores.
        assert look(limit) is None  # a stay without a ceiling is not told so
        late = look({**limit, "running": True})
        assert late is not None and late["outcome"] == "running"
        assert not any(w.calls(op) for op in ("pulls/update-branch", "pulls/update"))


def test_a_preflight_that_ran_out_of_its_limit_still_opens_its_gap_item_beside_the_ci_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression (the release after SY-DEP-OUTAGE-WAIT-CI-4): the need owner's dispatch is the
    CI-aware wait, and it still carries the stay's action. A preflight that ran out of its limit
    enters waiting with open-capability-gap, and that dispatch opens (or links) the preflight's
    gap item, as before the CI wait; a look never does. A wait on dependency:github-actions is
    still the CI status poll, dispatched or looked at, and opens no gap item."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from sortyard.kernel.capabilities import Repository
    from sortyard.kernel.preflight import NEED_OWNER, OPEN_GAP_ACTION, PREFLIGHT_NEED
    from sortyard.lane.github import DEPENDENCY
    from sortyard.lane.runtime import build
    from tests.gap_registry import InMemoryGapRegistry
    from tests.test_lane_github import REPO as REPOSITORY
    from tests.test_lane_github import TENANT, call
    from tests.test_lane_github import world as github_world

    gaps = InMemoryGapRegistry()
    monkeypatch.setattr(runtime, "PgGapRegistry", lambda connect: gaps)
    # No operator drain: the mocked database would read one in force (sy-operator-drain).
    monkeypatch.setattr(drain, "in_force", lambda connect: lambda tenant: False)
    declared = Repository(REPOSITORY)
    lane: Any = SimpleNamespace(repositories={REPOSITORY: declared})
    spec = SimpleNamespace(
        tenant=WS,
        lane="l",
        repository=REPOSITORY,
        base="main",
        needs=(),
        spec={},
        item="ITEM-1",
        title="t",
        admission=None,
        pushed=None,
    )
    monkeypatch.setattr(
        runtime,
        "Items",
        lambda connect: SimpleNamespace(
            spec=lambda t, i: spec,
            record_probe=None,
            reviewed_head=None,
            reviewed_commit=None,
            stay_open=None,
            serial=None,
            holding_open=None,
        ),
    )
    status: list[bool | None] = [True]  # the CI provider is down throughout
    reads: list[bool | None] = []

    def outage() -> bool | None:
        reads.append(status[0])
        return status[0]

    with github_world() as w:
        built = build(
            connect=MagicMock(),
            lanes={"l": lane},
            github=w.port,
            jobs=MagicMock(),
            config=MagicMock(),
            probes={"runner-pool": MagicMock()},
            choose=MagicMock(),
            ci_outage=outage,
        )
        dispatch, look = built.owners[NEED_OWNER], built.looks[NEED_OWNER]
        timed_out = {**call("waiting", action=OPEN_GAP_ACTION), "cause": "limit"}
        # A look at that wait opens nothing: only the dispatch acts on the action.
        assert look(timed_out) is None and gaps.all() == ()
        assert dispatch(timed_out) is None
        (gap,) = gaps.all()
        assert (gap.need, gap.items, gap.open) == (PREFLIGHT_NEED, (timed_out["item"],), True)
        assert gap.output.startswith("the preflight did not finish within its limit")
        assert [g.id for g in gaps.for_item(TENANT, timed_out["item"])] == [gap.id]
        # A second item that runs out of its preflight links to the same gap item.
        other = {**timed_out, "item": "ITEM-2"}
        assert dispatch(other) is None
        (same,) = gaps.all()
        assert same.id == gap.id and set(same.items) == {"ITEM-1", "ITEM-2"}
        assert reads == []  # no CI status was read for a preflight wait
        # The CI wait is still the CI wait, dispatched or looked at: it polls, opens nothing.
        ci_wait = {**call("waiting"), "detail": {"need": DEPENDENCY}}
        assert dispatch(ci_wait) is None and look(ci_wait) is None
        assert len(reads) == 2 and len(gaps.all()) == 1
        status[0] = False
        assert dispatch(ci_wait) == {"outcome": "operational", "detail": {}}


@requires_postgres
def test_a_withdrawn_items_job_still_running_past_the_limit_is_collected_before_the_item_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4 (collect before delete): R is withdrawn while its fix Job's pod runs on a node. Its
    record step does not delete the Job, and past `CLEANUP_ESCALATE_AFTER` it escalates once
    but keeps the collection pending: the workflow does not complete and the Job stays, until
    the pod has ended; then the Job is collected and deleted and the item's end completes."""
    monkeypatch.setattr(runtime, "UNREAD_FIRST_AFTER", 1.0)
    monkeypatch.setattr(runtime, "CLEANUP_ESCALATE_AFTER", 2.0)

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.held, w.red_once = {"R:fix"}, {"R"}
            assert w.admit("R").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: fix_launched(w, "R"), "R mid-fix")
                (job,) = left_in_cluster(w, "R")["job"]
                pod = w.cluster._pod_of(job)
                pod["spec"]["nodeName"] = "node-1"  # bound to a node: it may start
                pod["status"] = {"phase": "Running"}
                assert withdraw(w, "R") == 202
                await drive(w, service, lambda: bool(escalations(w, "R")), "R escalated")
                for _ in range(3):
                    await service.run_pass()
                    await w.turn()
                assert job in left_in_cluster(w, "R")["job"]  # kept: not collected
                recorded = await w.engine.recorded(workflow_id(WS, "R"))
                assert recorded is None or recorded.status != "completed"
                w.cluster.fail(job)  # its deadline ended it: its pod is gone
                await until(
                    lambda: w.engine.recorded(workflow_id(WS, "R")),
                    lambda done: done.status == "completed",
                    "the workflow of R ended",
                )
            finally:
                await service.kill()
            assert left_in_cluster(w, "R")["job"] == []
            (escalated,) = escalations(w, "R")
            assert "job_collection_pending" in escalated["facts"]

    asyncio.run(scenario())


@requires_postgres
def test_a_withdrawn_items_jobs_not_listed_past_the_limit_are_collected_before_the_item_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4 (collect before delete; no path gives up after a time limit): R is withdrawn mid-fix
    while the cluster refuses to list or read its Jobs, so nothing of them is collected. Past
    `CLEANUP_ESCALATE_AFTER` its record step escalates once but does not give up: the workflow
    does not complete and the Job stays, until the Jobs are read again; then the Job is
    collected and deleted and the item's end completes."""
    monkeypatch.setattr(runtime, "UNREAD_FIRST_AFTER", 1.0)
    monkeypatch.setattr(runtime, "CLEANUP_ESCALATE_AFTER", 2.0)

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.held, w.red_once = {"R:fix"}, {"R"}
            assert w.admit("R").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: fix_launched(w, "R"), "R mid-fix")
                (job,) = left_in_cluster(w, "R")["job"]
                w.cluster.refuse[("GET", "job")] = 500
                assert withdraw(w, "R") == 202
                await drive(w, service, lambda: bool(escalations(w, "R")), "R escalated")
                for _ in range(3):
                    await service.run_pass()
                    await w.turn()
                assert job in left_in_cluster(w, "R")["job"]  # kept: not collected
                recorded = await w.engine.recorded(workflow_id(WS, "R"))
                assert recorded is None or recorded.status != "completed"
                del w.cluster.refuse[("GET", "job")]
                await until(
                    lambda: w.engine.recorded(workflow_id(WS, "R")),
                    lambda done: done.status == "completed",
                    "the workflow of R ended",
                )
            finally:
                await service.kill()
            assert left_in_cluster(w, "R")["job"] == []
            (escalated,) = escalations(w, "R")
            assert "job_collection_pending" in escalated["facts"]
            assert "job_cleanup_refused" not in escalated["facts"]

    asyncio.run(scenario())


@requires_postgres
def test_a_merged_items_end_collects_and_deletes_every_job_before_the_merge_is_recorded(
    tmp_path: pathlib.Path,
) -> None:
    """R4 (collect before delete) after the last worker observation: an item that merges is
    at its end, so its Jobs are collected from their containers' own results and deleted once
    final before the merge is recorded; none is left for a push nobody audits."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            assert w.admit("M").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("M") == "merged", "M merged")
            finally:
                await service.kill()
            assert w.path("M") == HAPPY
            assert left_in_cluster(w, "M")["job"] == []

    asyncio.run(scenario())


def test_a_built_head_gets_its_pull_request_or_the_stay_names_the_missing_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sy-branch-reuse-after-merge, CASE 3: the executor's look opens the pull request of the
    head a built Job pushed, on the admission's own branch; when GitHub refuses to open it (403),
    the stay ends by its failure route with a reason naming the missing pull request, never an
    exception out of the look and never a wait in checking."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from sortyard.kernel.capabilities import Repository
    from sortyard.kernel.item import ENDED
    from sortyard.lane.runtime import build
    from tests.test_lane_github import REPO as REPOSITORY
    from tests.test_lane_github import call
    from tests.test_lane_github import world as github_world

    lane: Any = SimpleNamespace(repositories={REPOSITORY: Repository(REPOSITORY)})
    spec = SimpleNamespace(
        tenant=WS,
        lane="l",
        repository=REPOSITORY,
        base="main",
        needs=(),
        spec={},
        item="ITEM-1",
        title="t",
        admission=7,
        pushed=None,
    )
    items = MagicMock()
    items.spec = lambda t, i: spec
    items.recorded_growth = lambda t, i: []  # no scope growth recorded
    monkeypatch.setattr(runtime, "Items", lambda connect: items)
    replies: list[Any] = []

    def launcher(*args: Any, **kwargs: Any) -> Any:
        fake = MagicMock()
        fake.owners.return_value = {}
        fake.observe.side_effect = lambda stay: replies.pop(0)
        return fake

    monkeypatch.setattr(runtime, "Launcher", launcher)
    with github_world() as w:
        built = build(
            connect=MagicMock(),
            lanes={"l": lane},
            github=w.port,
            jobs=MagicMock(),
            config=MagicMock(),
            probes={"runner-pool": MagicMock()},
            choose=MagicMock(),
        )
        building = call("building")
        owner = built.looks[building["owner"]]

        def look(stay: Any) -> Any:
            return owner(stay)

        head = w.fake.push(w.repo, "sy/ITEM-1@a7")
        replies.append({"outcome": "built", "detail": {}})
        assert look(building)["outcome"] == "built"
        pull = w.repo.pull_of("sy/ITEM-1@a7")
        assert pull.open and pull.head == head  # checks run on the pushed head

        pull.open = False  # gone again, and now GitHub refuses to open one
        w.fake.refuse_once("pulls/create", 403)
        replies.append({"outcome": "built", "detail": {}})
        ended = look(building)
        assert ended["outcome"] == ENDED and ended["detail"]["route"] == "failure"
        assert "no pull request for branch sy/ITEM-1@a7" in ended["detail"]["reason"]
        assert "built" in ended["detail"]["reason"]

        replies.append({"outcome": "stuck", "detail": {}})  # nothing pushed: nothing opened
        assert look(building)["outcome"] == "stuck"


def test_a_checking_limit_with_the_status_unread_still_finds_a_branch_with_no_pull_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sy-branch-reuse-after-merge, finding 2 (run 10): at a checking stay's limit with the CI
    provider's status page unread, a pushed branch with no pull request is still found. CASE 1:
    GitHub refuses to open one (403): the stay ends by its failure route naming the missing pull
    request. CASE 2: GitHub opens it: the stay waits. CASE 3: with the pull request there, the
    look waits as before ('the CI provider's status was not read'), though the head's required
    check passed: read, the same look answers green."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from sortyard.kernel.capabilities import Repository
    from sortyard.kernel.item import ENDED, LIMIT_STATUS
    from sortyard.lane.runtime import build
    from tests.test_lane_github import REPO as REPOSITORY
    from tests.test_lane_github import call
    from tests.test_lane_github import world as github_world

    lane: Any = SimpleNamespace(repositories={REPOSITORY: Repository(REPOSITORY)})
    spec = SimpleNamespace(
        tenant=WS,
        lane="l",
        repository=REPOSITORY,
        base="main",
        needs=(),
        spec={},
        item="ITEM-1",
        title="t",
        admission=7,
        pushed=None,
    )
    items = MagicMock()
    items.spec = lambda t, i: spec
    items.recorded_growth = lambda t, i: []  # no scope growth recorded
    monkeypatch.setattr(runtime, "Items", lambda connect: items)
    status: dict[str, bool | None] = {"read": None}  # None: the status page cannot be read
    with github_world() as w:
        built = build(
            connect=MagicMock(),
            lanes={"l": lane},
            github=w.port,
            jobs=MagicMock(),
            config=MagicMock(),
            probes={"runner-pool": MagicMock()},
            choose=MagicMock(),
            ci_outage=lambda: status["read"],
        )
        limit = {**call("checking"), "cause": LIMIT_STATUS}
        look = built.looks[limit["owner"]]
        branch = "sy/ITEM-1@a7"
        head = w.fake.push(w.repo, branch)
        # The head's required check passed: only the unread status keeps the look from green.
        w.fake.protect(w.repo, "main", ["test"])
        w.fake.check(w.repo, head, "test")

        # CASE 1: no pull request, and GitHub refuses to open one.
        w.fake.refuse_once("pulls/create", 403)
        ended = look(limit)
        assert ended is not None and ended["outcome"] == ENDED
        assert ended["detail"]["route"] == "failure"
        assert f"no pull request for branch {branch}" in ended["detail"]["reason"]
        assert not [p for p in w.repo.pulls if p.branch == branch]

        # CASE 2: GitHub opens it; the stay waits for the next look.
        assert look(limit) is None
        pull = w.repo.pull_of(branch)
        assert pull is not None and pull.open and pull.head == head

        # CASE 3: the pull request is there: waiting on the unread status, as before.
        creates = w.calls("pulls/create")
        assert look(limit) is None
        assert w.calls("pulls/create") == creates
        assert [p.number for p in w.repo.pulls if p.branch == branch] == [pull.number]

        # The same look with the status page read operational: the passing check is green.
        status["read"] = False
        green = look(limit)
        assert green is not None and green["outcome"] == "green"
        assert green["detail"]["head"] == head and green["detail"]["checks"] == ["test"]
