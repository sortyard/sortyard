"""Acceptance (SY-V3-RELEASE-QUEUE, SORTYARD-245): the release workflow of a product queues
merged commits and the newest wins.

The release workflow, its steps, the watcher and the GitHub client run real and in-process, on
a real engine (the engine's development server, `sortyard.engine.testing.local_engine`).
GitHub is the strict fake held to GitHub's published description (`tests/fake_github.py`),
reached over HTTP by the real App client (`HttpReleaseGitHub`); it refuses what the description
does not document, and every test ends with its `verify()`. Merges are made on the fake (a pull
request merged into main); the watcher signals the head; the dispatched run is finished on the
fake as walwarden's canary stage would finish it, naming each site's image in an annotation.
No test depends on a deployment or the network.
"""

from __future__ import annotations

import asyncio
import hashlib
import pathlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

import pytest

from sortyard.engine import Engine, Registry
from sortyard.engine.testing import local_engine
from sortyard.kernel.item import ITEM_WORKFLOW, start_item
from sortyard.kernel.item import register as register_item
from sortyard.kernel.states import shipped
from sortyard.release import cli, service
from sortyard.release import config as configs
from sortyard.release.config import ConfigError, Product
from sortyard.release.github import ANNOTATION, DISPATCH, READS, HttpReleaseGitHub
from sortyard.release.queue import (
    FAILED,
    MERGE_SIGNAL,
    RELEASE_WORKFLOW,
    SUCCEEDED,
    TASK_QUEUE,
    TURN_STEP,
    WALK_STEP,
    register,
    start_arg,
    workflow_id,
)
from sortyard.release.service import Watcher, start
from tests.fake_github import APP_ID, GRANTED, KEY, PEM, FakeGitHub, FakeRepo, serving
from tests.test_item_workflow import Fakes

REPO = "noncelogic/walwarden"
DEPLOY = ".github/workflows/deploy.yml"
# The installation as SY-DEC-018 asks for it: actions write on walwarden (a follow-up).
GRANT = {**GRANTED, "actions": "write"}
PRODUCT = replace(
    configs.load("walwarden"), run_limit_seconds=30, turn_limit_seconds=30, poll_seconds=0.05
)
DEADLINE = 60.0
T = TypeVar("T")


def image(site: str, commit: str) -> str:
    digest = hashlib.sha256(f"{site} {commit}".encode()).hexdigest()
    return f"walwarden.azurecr.io/walwarden-{site}@sha256:{digest}"


async def until(read: Callable[[], Awaitable[T]], accept: Callable[[T], bool], what: str) -> T:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + DEADLINE
    while True:
        value = await read()
        if accept(value):
            return value
        if loop.time() > deadline:
            raise AssertionError(f"timed out waiting for {what}; last read: {value!r}")
        await asyncio.sleep(0.02)


@dataclass
class World:
    fake: FakeGitHub
    repo: FakeRepo
    engine: Engine
    watcher: Watcher
    releases: list[dict[str, Any]] = field(default_factory=list)

    async def merge(self, branch: str) -> tuple[int, str]:
        """A pull request merges into main, and the watcher's next pass sees the new head."""
        number, sha = self.fake.merged_pull(self.repo, branch)
        assert await self.watcher.run_once() == {"walwarden": sha}
        return number, sha

    async def dispatched(self, count: int) -> int:
        """Wait for the `count`th workflow_dispatch; the id of its run."""

        async def read() -> list[dict[str, Any]]:
            return [run for run in self.repo.actions if run["event"] == "workflow_dispatch"]

        runs = await until(read, lambda runs: len(runs) >= count, f"dispatch {count}")
        return int(runs[count - 1]["id"])

    def finish(self, run: int, conclusion: str = "success", sites: tuple[str, ...] = ()) -> None:
        """The dispatched run completes, naming the image of each of `sites` (default: all)."""
        commit = self.fake.run_of(self.repo, run)["head"]
        named = sites or PRODUCT.sites
        notes = tuple((ANNOTATION, f"{site} {image(site, commit)}") for site in named)
        self.fake.finish_run(self.repo, run, conclusion, notes if conclusion == "success" else ())

    async def released(self, count: int) -> list[dict[str, Any]]:
        async def read() -> list[dict[str, Any]]:
            return list(self.releases)

        return await until(read, lambda found: len(found) >= count, f"release {count}")

    async def signals(self) -> int:
        recorded = await self.engine.recorded(workflow_id("walwarden"))
        return len(recorded.signals)


@asynccontextmanager
async def world(
    product: Product = PRODUCT, granted: dict[str, str] | None = None
) -> AsyncIterator[World]:
    fake = FakeGitHub(APP_ID, KEY.public_key())
    with serving(fake) as url:
        repo = fake.repo(REPO, GRANT if granted is None else granted)
        fake.workflow(repo, DEPLOY, "deploy", dispatch=("stage", "sha"))
        port = HttpReleaseGitHub(APP_ID, PEM, base_url=url)
        releases: list[dict[str, Any]] = []
        registry = Registry()
        register(registry, port, releases.append)
        async with local_engine(TASK_QUEUE) as local:
            worker = asyncio.create_task(local.engine.run_worker(registry))
            try:
                await start(local.engine, [product])
                watcher = Watcher(port, local.engine, [product])
                yield World(fake, repo, local.engine, watcher, releases)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
    fake.verify()


def test_newest_wins_and_superseded_candidates_are_named_in_the_release_that_includes_them() -> (
    None
):
    """newest wins; superseded candidates are named in the release that includes them (and:
    two merges during one release give one next release of the newer commit, naming both
    items)"""

    async def scenario() -> World:
        async with world() as w:
            first_item, first = await w.merge("pr-1")
            run_1 = await w.dispatched(1)
            # Two merges while release 1 runs: they queue.
            second_item, second = await w.merge("pr-2")
            third_item, third = await w.merge("pr-3")
            await until(w.signals, lambda n: n == 3, "both merges signalled")
            await asyncio.sleep(0.5)
            assert len(w.repo.dispatched) == 1 and w.releases == []
            w.finish(run_1)
            run_2 = await w.dispatched(2)
            w.finish(run_2)
            one, two = await w.released(2)
            await asyncio.sleep(0.5)  # nothing more is released: the queue is empty
            assert len(w.releases) == 2 and len(w.repo.dispatched) == 2
            # Release 1: the first merge alone.
            assert (one["number"], one["commit"], one["outcome"]) == (1, first, SUCCEEDED)
            assert one["items"] == [first_item] and one["superseded"] == []
            assert one["run"] == {
                "id": run_1,
                "url": f"{w.fake.url}/repos/{REPO}/actions/runs/{run_1}",
                "status": "completed",
                "conclusion": "success",
            }
            assert one["images"] == {site: [image(site, first)] for site in PRODUCT.sites}
            # Release 2: one release of the newer commit, naming both items; the older merge
            # is superseded and recorded as included in it.
            assert (two["number"], two["commit"], two["outcome"]) == (2, third, SUCCEEDED)
            assert two["candidates"] == [third, second]
            assert two["superseded"] == [second]
            assert two["items"] == [second_item, third_item]
            assert [(m["sha"], m["pulls"]) for m in two["merges"]] == [
                (third, [third_item]),
                (second, [second_item]),
            ]
            assert two["since"] == first and two["carried"] == [] and not two["truncated"]
            assert two["queued"] == [second, third]
            assert two["images"] == {site: [image(site, third)] for site in PRODUCT.sites}
            assert two["run"]["id"] == run_2
            # It does not build: it dispatches the canary stage for the commit, as data says.
            assert w.repo.dispatched == [
                ("deploy.yml", "main", {"stage": "canary", "sha": first}),
                ("deploy.yml", "main", {"stage": "canary", "sha": third}),
            ]
            # The watcher signalling the same head again releases nothing twice.
            w.watcher.signalled.clear()
            assert await w.watcher.run_once() == {"walwarden": third}
            await until(w.signals, lambda n: n == 4, "the repeated head signalled")
            await asyncio.sleep(0.5)
            assert len(w.releases) == 2 and len(w.repo.dispatched) == 2
            return w

    w = asyncio.run(scenario())
    # The token that dispatched asked for actions write alone; the reads for reads only.
    asked = [
        seen.body["permissions"] for seen in w.fake.seen("apps/create-installation-access-token")
    ]
    assert DISPATCH in asked and READS in asked and len(asked) == 2


def test_a_failed_build_ends_the_release_as_failed_and_does_not_block_the_queue() -> None:
    """a failed build ends the release as failed and does not block the queue (and: a release
    whose build fails is recorded failed and the next merge still releases)"""

    async def scenario() -> list[dict[str, Any]]:
        async with world() as w:
            first_item, first = await w.merge("pr-1")
            w.finish(await w.dispatched(1), "failure")
            (one,) = await w.released(1)
            assert (one["commit"], one["outcome"]) == (first, FAILED)
            assert one["reason"] == f"run {one['run']['id']} concluded failure"
            assert one["images"] == {}
            # The next merge still releases, and names the failed release's items too: they
            # never went out.
            second_item, second = await w.merge("pr-2")
            w.finish(await w.dispatched(2))
            _, two = await w.released(2)
            assert (two["commit"], two["outcome"], two["reason"]) == (second, SUCCEEDED, "")
            assert two["candidates"] == [second] and two["superseded"] == []
            assert two["carried"] == [first]
            assert two["items"] == [first_item, second_item]
            # A run that succeeds but names no image for a site is no success either.
            third_item, _ = await w.merge("pr-3")
            w.finish(await w.dispatched(3), sites=("web",))
            *_, three = await w.released(3)
            assert three["outcome"] == FAILED and "for site docs" in three["reason"]
            assert three["items"] == [third_item] and three["since"] == second
            return w.releases

    releases = asyncio.run(scenario())
    assert [release["number"] for release in releases] == [1, 2, 3]


def test_a_dispatch_github_refuses_fails_the_release_and_the_next_merge_releases() -> None:
    """Without actions write the dispatch is refused: the release fails at once, and once the
    App has the permission (a follow-up on walwarden) the next merge releases."""

    async def scenario() -> list[dict[str, Any]]:
        async with world(granted=GRANTED) as w:  # actions: read
            _, first = await w.merge("pr-1")
            (one,) = await w.released(1)
            assert (one["commit"], one["outcome"], one["run"]) == (first, FAILED, None)
            assert "dispatch" in one["reason"] and "422" in one["reason"]
            assert w.repo.dispatched == []
            w.fake.granted["noncelogic"]["actions"] = "write"
            _, second = await w.merge("pr-2")
            w.finish(await w.dispatched(1))
            _, two = await w.released(2)
            assert (two["commit"], two["outcome"], two["carried"]) == (second, SUCCEEDED, [first])
            return w.releases

    asyncio.run(scenario())


def test_a_run_that_does_not_finish_fails_the_release_and_holds_the_next_until_it_ends() -> None:
    """A run past the run limit fails its release. The next merge still releases, but not while
    that run (or any run of deploy.yml) is queued or in progress: one release holds the write
    turn (SY-DEC-018)."""

    async def scenario() -> None:
        product = replace(PRODUCT, run_limit_seconds=1.5)
        async with world(product) as w:
            await w.merge("pr-1")
            stale = await w.dispatched(1)
            w.fake.start_run(w.repo, stale)
            (one,) = await w.released(1)
            assert one["outcome"] == FAILED
            assert one["reason"].startswith(f"run {stale} did not finish within 0:00:01.5")
            assert one["run"]["status"] == "in_progress"
            _, second = await w.merge("pr-2")
            await asyncio.sleep(1.0)
            assert len(w.repo.dispatched) == 1  # the stale run holds the turn
            w.fake.finish_run(w.repo, stale, "cancelled")
            w.finish(await w.dispatched(2))
            _, two = await w.released(2)
            assert (two["commit"], two["outcome"]) == (second, SUCCEEDED)

    asyncio.run(scenario())


def test_one_release_per_product_holds_the_write_turn() -> None:
    """A product has one release workflow (its id), it dispatches nothing while a run of the
    deploy workflow is queued or in progress, and a turn not free within its limit fails the
    release, after which the next merge releases."""

    async def scenario() -> None:
        product = replace(PRODUCT, turn_limit_seconds=1.0)
        async with world(product) as w:
            with pytest.raises(ValueError):
                await w.engine.start(RELEASE_WORKFLOW, workflow_id("walwarden"), start_arg(product))
            await start(w.engine, [product])  # already started: left as it is
            # A push run of deploy.yml (the merge's own, under RELEASE_OWNER=deploy-yml) runs.
            deploy = next(each for each in w.repo.workflows if each["path"] == DEPLOY)
            push = w.fake.workflow_run(w.repo, deploy, None)
            _, first = await w.merge("pr-1")
            (one,) = await w.released(1)
            assert one["outcome"] == FAILED and one["run"] is None
            assert one["reason"].startswith("no write turn within 0:00:01")
            assert str(push) in one["reason"] and w.repo.dispatched == []
            waited = _at(one["ended_at"]) - _at(one["started_at"])
            assert waited >= timedelta(seconds=1)  # it waited out the turn limit
            # The push run ends; the next merge takes the turn.
            w.fake.run_of(w.repo, push)["conclusion"] = "success"
            _, second = await w.merge("pr-2")
            w.finish(await w.dispatched(1))
            _, two = await w.released(2)
            assert (two["commit"], two["outcome"], two["carried"]) == (second, SUCCEEDED, [first])

    asyncio.run(scenario())


def test_the_item_workflow_is_unchanged_and_merge_stays_the_items_end() -> None:
    """the item workflow unchanged: merge stays the item's end. An item runs to merged on the
    kernel's worker while the release workflow runs on its own; the item's workflow ends at its
    merge, with the release of that merge still in flight, and nothing of one is on the
    other's worker."""
    fakes = Fakes()
    fake = FakeGitHub(APP_ID, KEY.public_key())
    repo = fake.repo(REPO, GRANT)
    fake.workflow(repo, DEPLOY, "deploy", dispatch=("stage", "sha"))
    merged: list[tuple[int, str]] = []
    item_registry = Registry()
    owners = _owners(fakes, lambda: merged.append(fake.merged_pull(repo, "sortyard/ITEM-1")))
    register_item(item_registry, owners=owners, decide=fakes.decide, record=fakes.record)
    release_registry = Registry()

    async def scenario() -> tuple[Any, list[dict[str, Any]]]:
        with serving(fake) as url:
            port = HttpReleaseGitHub(APP_ID, PEM, base_url=url)
            releases: list[dict[str, Any]] = []
            register(release_registry, port, releases.append)
            async with local_engine() as local:
                items = local.engine
                releasing = await Engine.connect(local.target, task_queue=TASK_QUEUE)
                workers = [
                    asyncio.create_task(items.run_worker(item_registry)),
                    asyncio.create_task(releasing.run_worker(release_registry)),
                ]
                try:
                    await start(releasing, [PRODUCT])
                    identifier = await start_item(items, "ITEM-1", tenant="acme")
                    result = await asyncio.wait_for(items.result(identifier), DEADLINE)
                    # The item ended at merge. Its release starts only from the watcher's read
                    # of main, and is still in flight when the item has long ended.
                    watcher = Watcher(port, releasing, [PRODUCT])
                    ((number, sha),) = merged
                    assert await watcher.run_once() == {"walwarden": sha}
                    run = await until(
                        lambda: _dispatches(repo), lambda runs: len(runs) == 1, "the dispatch"
                    )
                    assert (await items.recorded(identifier)).status == "completed"
                    assert releases == []
                    world = World(fake, repo, releasing, watcher, releases)
                    world.finish(run[0])
                    (release,) = await world.released(1)
                    assert (release["commit"], release["items"]) == (sha, [number])
                finally:
                    for worker in workers:
                        worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
        return result, releases

    result, releases = asyncio.run(scenario())
    fake.verify()
    assert result == {"item": "ITEM-1", "tenant": "acme", "state": "merged", "transitions": 7}
    assert fakes.states()[-1] == "merged"
    # Merged is terminal in the shipped table: no state follows it, no owner is called in it.
    end = shipped().state("merged")
    assert end.terminal and end.owner is None and not end.next
    assert all(call["state"] != "merged" for call in fakes.calls)
    # The two workflows share no worker: the item's registry has no release workflow or step,
    # and the release's none of the item's.
    assert set(item_registry.workflows) == {ITEM_WORKFLOW}
    assert set(release_registry.workflows) == {RELEASE_WORKFLOW}
    assert not any(name.startswith("sortyard.release") for name in item_registry.steps)
    assert not any(name.startswith("sortyard.item") for name in release_registry.steps)
    assert len(releases) == 1


def _owners(fakes: Fakes, merge: Callable[[], None]) -> dict[str, Callable[[Any], Any]]:
    """The shipped table's owners, all answering at once; the merge adapter merges the pull
    request on the fake GitHub as it answers merged."""
    table = shipped()
    owners: dict[str, Callable[[Any], Any]] = {
        state.owner: fakes.owner for state in table.states.values() if state.owner
    }

    def merging(call: Any) -> Any:
        merge()
        return fakes.owner(call)

    owners["merge-adapter"] = merging
    return owners


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


async def _dispatches(repo: FakeRepo) -> list[int]:
    return [int(run["id"]) for run in repo.actions if run["event"] == "workflow_dispatch"]


def test_the_release_configuration_is_data_and_is_checked_in_full(tmp_path: pathlib.Path) -> None:
    """The product release configuration: walwarden ships first; a file that cannot be read in
    full is refused, naming what is wrong."""
    walwarden = configs.load("walwarden")
    assert (walwarden.repository, walwarden.branch, walwarden.workflow) == (
        REPO,
        "main",
        "deploy.yml",
    )
    assert (walwarden.ref, walwarden.stage, walwarden.sites) == ("main", "canary", ("web", "docs"))
    assert Product.from_dict(walwarden.to_dict()) == walwarden
    text = (configs.PRODUCTS / "walwarden.toml").read_text()
    for broken, said in (
        (text.replace("version = 1", "version = 2"), "version = 1"),
        (text.replace('stage = "canary"\n', ""), "missing ['stage']"),
        (text + 'extra = "x"\n', "unknown ['extra']"),
        (text.replace('sites = ["web", "docs"]', "sites = []"), "sites"),
        (text.replace("poll-seconds = 20", "poll-seconds = 0"), "poll-seconds"),
        (text + "walk-page = 0\n", "walk-page"),
        (text + "walk-page = 50\nwalk-cap = 10\n", "walk-cap is at least walk-page"),
        (text.replace('repository = "noncelogic/walwarden"', 'repository = "x"'), "owner/name"),
        ("version = ", "the configuration"),
    ):
        with pytest.raises(ConfigError, match=said.replace("[", r"\[").replace("]", r"\]")):
            configs.parse(broken)
    with pytest.raises(ConfigError):
        configs.load("../walwarden")
    other = tmp_path / "drill.toml"
    other.write_text(text.replace('product = "walwarden"', 'product = "walwarden-drill"'))
    assert [p.product for p in service.products_from(f"walwarden, {other}")] == [
        "walwarden",
        "walwarden-drill",
    ]
    with pytest.raises(ConfigError):
        service.products_from("walwarden,walwarden")


def test_the_service_names_a_missing_setting_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in service.REQUIRED:
        monkeypatch.delenv(name, raising=False)
    assert service.main([]) == 2
    said = capsys.readouterr().err
    assert all(name in said for name in service.REQUIRED)
    # The same through the release side's command line.
    assert cli.main(["queue", "--once"]) == 2
    said = capsys.readouterr().err
    assert all(name in said for name in service.REQUIRED)


def test_a_commit_signalled_again_in_a_batch_drops_only_itself() -> None:
    """Release A ends with [B, A] buffered (B merged, then A's head signalled again, as a
    restarted watcher does): A is dropped and B is still released (Codex review of PR 65)."""

    async def scenario() -> None:
        async with world() as w:
            _, first = await w.merge("pr-1")
            run_1 = await w.dispatched(1)
            second_item, second = await w.merge("pr-2")
            await w.engine.signal(workflow_id("walwarden"), MERGE_SIGNAL, {"sha": first})
            await until(w.signals, lambda n: n == 3, "B, then A again, signalled")
            w.finish(run_1)
            w.finish(await w.dispatched(2))
            one, two = await w.released(2)
            assert one["commit"] == first
            assert (two["commit"], two["outcome"], two["items"]) == (
                second,
                SUCCEEDED,
                [second_item],
            )
            assert two["queued"] == [second, first]
            assert w.repo.dispatched[1][2] == {"stage": "canary", "sha": second}

    asyncio.run(scenario())


def test_a_walk_longer_than_a_page_reads_on_and_names_every_merge() -> None:
    """A succeeds; then B, C and D merge while it runs, three merges past a page of two. The
    release of D reads a second page, succeeds and names all three (a lane never stands still
    because more merged than one page holds)."""

    async def scenario() -> None:
        async with world(replace(PRODUCT, walk_page=2)) as w:
            _, first = await w.merge("pr-a")
            run_1 = await w.dispatched(1)
            items, shas = [], []
            for name in ("pr-b", "pr-c", "pr-d"):
                number, sha = await w.merge(name)
                items.append(number)
                shas.append(sha)
            w.finish(run_1)
            w.finish(await w.dispatched(2))
            _, two = await w.released(2)
            assert (two["commit"], two["outcome"], two["truncated"]) == (shas[-1], SUCCEEDED, False)
            assert two["items"] == items and two["since"] == first
            assert two["candidates"] == shas[::-1] and two["superseded"] == shas[-2::-1]
            recorded = await w.engine.recorded(workflow_id("walwarden"))
            assert recorded.finished_steps.count(WALK_STEP) == 3  # A's one, D's two pages

    asyncio.run(scenario())


def test_a_walk_that_hits_its_hard_cap_fails_as_incomplete_without_moving_the_baseline() -> None:
    """With walk-cap 2, B, C and D past A cannot all be read: the release of D fails as
    incomplete before any dispatch, and the last success stays A, so a later release still
    walks back to A (Codex review of PR 65)."""

    async def scenario() -> None:
        async with world(replace(PRODUCT, walk_page=1, walk_cap=2)) as w:
            _, first = await w.merge("pr-a")
            run_1 = await w.dispatched(1)
            await w.merge("pr-b")
            await w.merge("pr-c")
            _, fourth = await w.merge("pr-d")
            w.finish(run_1)
            one, two = await w.released(2)
            assert one["outcome"] == SUCCEEDED
            assert (two["commit"], two["outcome"], two["run"]) == (fourth, FAILED, None)
            assert two["truncated"] and two["reason"].startswith("incomplete: 2 commits back")
            assert "walk-cap" in two["reason"] and len(two["merges"]) == 2
            assert len(w.repo.dispatched) == 1
            _, fifth = await w.merge("pr-e")
            *_, three = await w.released(3)
            assert (three["commit"], three["since"], three["outcome"]) == (fifth, first, FAILED)
            assert len(w.repo.dispatched) == 1

    asyncio.run(scenario())


def test_a_turn_read_after_its_deadline_grants_no_dispatch() -> None:
    """The deploy run clears on a read made after the turn's deadline (the poll interval is
    longer than what is left): that read does not grant the turn (Codex review of PR 65)."""
    now = [1_800_000_000.0]
    fake = FakeGitHub(APP_ID, KEY.public_key(), clock=lambda: now[0])
    with serving(fake) as url:
        repo = fake.repo(REPO, GRANT)
        deploy = fake.workflow(repo, DEPLOY, "deploy", dispatch=("stage", "sha"))
        busy = fake.workflow_run(repo, deploy, None)
        until_at = now[0] + 1.0

        def arriving(seen: Any) -> None:
            if seen.operation == "actions/list-workflow-runs" and now[0] >= until_at:
                fake.run_of(repo, busy)["conclusion"] = "success"

        fake.arriving = arriving
        registry = Registry()
        port = HttpReleaseGitHub(APP_ID, PEM, base_url=url, clock=lambda: now[0])
        clock = lambda: now[0]  # noqa: E731
        register(registry, port, lambda _: None, clock=clock, sleep=_advance(now))
        product = replace(PRODUCT, poll_seconds=0.6)
        until_text = datetime.fromtimestamp(until_at, UTC).isoformat()
        answer = registry.steps[TURN_STEP].function(
            {"product": product.to_dict(), "until": until_text}
        )
    assert answer == {"busy": ["the limit passed"]}
    assert fake.run_of(repo, busy)["conclusion"] == "success"  # it did clear, too late
    fake.verify()


def _advance(now: list[float]) -> Callable[[float], None]:
    def sleep(seconds: float) -> None:
        now[0] += seconds

    return sleep


def test_every_page_of_a_runs_jobs_and_annotations_is_read() -> None:
    """A second, different web image on the second page of annotations fails the release, and
    an image named by a job on the second page of jobs is found (Codex review of PR 65)."""

    async def scenario() -> dict[str, Any]:
        async with world() as w:
            _, first = await w.merge("pr-1")
            run_1 = await w.dispatched(1)
            notes = (
                (ANNOTATION, f"web {image('web', first)}"),
                (ANNOTATION, f"docs {image('docs', first)}"),
                *(("lint", f"note {n}") for n in range(98)),
                (ANNOTATION, f"web {image('web', 'other')}"),
            )
            w.fake.finish_run(w.repo, run_1, "success", notes)
            (one,) = await w.released(1)
            return one

    one = asyncio.run(scenario())
    assert one["outcome"] == FAILED and "for site web" in one["reason"]
    assert len(one["images"]["web"]) == 2

    fake = FakeGitHub(APP_ID, KEY.public_key())
    with serving(fake) as url:
        repo = fake.repo(REPO, GRANT)
        deploy = fake.workflow(repo, DEPLOY, "deploy", dispatch=("stage", "sha"))
        run = fake.workflow_run(repo, deploy, None)
        fake.finish_run(repo, run, "success")
        reference = image("web", "x")
        fake.run_of(repo, run)["jobs"] = [
            {"id": 80_000 + n, "name": f"job {n}", "notes": []} for n in range(100)
        ] + [{"id": 80_100, "name": "canary", "notes": [(ANNOTATION, f"web {reference}")]}]
        found = HttpReleaseGitHub(APP_ID, PEM, base_url=url).images(REPO, run)
    assert found == {"web": [reference]}
    pages = [seen.query["page"] for seen in fake.seen("actions/list-jobs-for-workflow-run")]
    assert pages == ["1", "2"]
    fake.verify()
