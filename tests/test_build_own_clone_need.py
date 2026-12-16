"""Acceptance (sy-build-own-clone-not-dependency): a build never waits on a file in its own clone.

A build reported missing-dependency on `data:/work/clone/tests/...`, the spec's own acceptance
test that it was to write, and its item waited 2h+. Now the worker records such a need as an
ordinary failed build, "need is inside the clone: write <path>", pushing the commits the
credential guard checked, and the rebuild starts from them and is told the path (the item's
history): the item never waits on it. A need outside the
clone (a system library) still sends the item to waiting. The build brief says that acceptance
test files named in the spec are written by the build.

Each case runs the real lane and the real worker entry point (`clone`, `agent`, `push`, as a
Job's pod runs them) with a scripted builder (tests/worker_harness.py).
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import pytest

from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive, spec, world
from tests.worker_harness import agent_command, git, make_remote, remote_head, run_worker

TEST = "tests/test_widget.py"  # the acceptance test runtime_harness.spec() names
assert spec()["acceptance"][0]["test"] == TEST
OUTSIDE = "data:/usr/lib/libwidget.so.3"  # a system library: outside the clone
EARLY = {None, "planning", "admitted", "building", "preflight"}


def _runs(root: pathlib.Path) -> list[str]:
    """What the scripted builder was told on each run, in order."""
    lines = (root / "build.json.runs").read_text().splitlines()
    return [json.loads(line) for line in lines]


@requires_postgres
def test_a_missing_file_in_its_own_clone_is_a_failed_build_never_a_wait(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1 and CASE 3. The builder commits, then reports missing-dependency on data:<its
    clone>/<the spec's acceptance test>. The worker records an ordinary failed build, "need is
    inside the clone: write <path>", and pushes what it committed: the item takes a failed
    build's route (the decision, which rebuilds it once, from those commits and told the path,
    then a person) and never goes to waiting."""

    async def scenario() -> None:
        actions = {"build": f"missing-own:{TEST}"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            assert w.admit("OWN").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("OWN") == "escalated", "OWN up")
            finally:
                await service.kill()
            path = w.path("OWN")
            assert "waiting" not in path, path
            # Failed, rebuilt by the table's answer (resume), failed again: a person decides.
            assert path.count("building") == 2, path
            builds = [b for b in w.ran if b["item"] == "OWN" and b["mode"] == "build"]
            assert len(builds) == 2
            # CASE 3: the build brief says the spec's acceptance test files are the build's.
            text = builds[0]["text"]
            assert "Acceptance test files named in the spec are written by the build" in text
            # What it committed (the head the credential guard checked) was pushed, and the
            # rebuild starts from it, told the path to write.
            pushed = remote_head(w.bare, builds[0]["branch"])
            assert pushed is not None
            assert "first.txt" in _shown(w.bare, pushed)

            assert f"need is inside the clone: write {TEST}" in builds[1]["text"]
            assert len(_runs(tmp_path)) == 2

    asyncio.run(scenario())


@requires_postgres
def test_a_missing_dependency_outside_the_clone_still_waits(tmp_path: pathlib.Path) -> None:
    """CASE 2. A need outside the clone (a system library) sends the item to waiting, as
    before, and the builder is not run again in that Job."""

    async def scenario() -> None:
        actions = {"build": f"missing-once:fix.txt:{OUTSIDE}"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            assert w.admit("SYS").status == 201
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: (
                        any(b["item"] == "SYS" for b in w.ran)
                        and w.states().get("SYS") not in EARLY
                    ),
                    "SYS's build reported",
                )
                for _ in range(3):
                    await service.run_pass()
                    await w.turn()
            finally:
                await service.kill()
            assert w.states()["SYS"] == "waiting"
            assert w.path("SYS")[-1] == "waiting"
            builds = [b for b in w.ran if b["item"] == "SYS" and b["mode"] == "build"]
            assert len(builds) == 1

    asyncio.run(scenario())


BRANCH = "sortyard/OWN-1"


def _brief(bare: pathlib.Path, agent: list[str], **over: Any) -> dict[str, Any]:
    made = {
        "version": 1,
        "mode": "build",
        "tenant": "acme",
        "item": "OWN-1",
        "dispatch": 1,
        "repository": "walwarden/app",
        "clone_url": bare.as_uri(),
        "base": "main",
        "branch": BRANCH,
        "missing": True,
        "spec": {"outcome": "the widget works", "acceptance": [{"name": "w", "test": TEST}]},
        "agent": agent,
        "text": "Build OWN-1: the widget works.\n",
    }
    return {**made, **over}


def _shown(bare: pathlib.Path, head: str) -> list[str]:
    return git("ls-tree", "-r", "--name-only", head, cwd=bare).splitlines()


def test_an_own_clone_need_is_a_failed_build_that_pushes_its_checked_work(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1 (R5): the builder committed and named its own acceptance test as missing. The
    worker never answers missing-dependency for it: the build fails, saying the file is its to
    write, and the commits the credential guard checked (exit 0) are pushed, so the next build
    starts from them."""
    bare = make_remote(tmp_path)
    agent = agent_command(tmp_path, f"missing-own:{TEST}", "build")
    status, text = run_worker(tmp_path / "job", _brief(bare, agent))
    assert status == 1, text
    result = json.loads(text)
    assert result["outcome"] == "failed", result
    assert f"need is inside the clone: write {TEST}" in result["reason"]
    assert result["pushed"] == remote_head(bare, BRANCH)
    assert "first.txt" in _shown(bare, result["pushed"])
    assert len(_runs(tmp_path)) == 1


@pytest.mark.parametrize(
    ("how", "waits"),
    [("outlink", True), ("inlink", False)],
)
def test_where_the_need_resolves_decides_not_its_text(
    tmp_path: pathlib.Path, how: str, waits: bool
) -> None:
    """CASE 1 and CASE 2: a need under a link in the clone to a directory outside it (a vendor
    link to a system library) is outside, and waits; a need that reaches the clone through a link
    outside it is the build's own file: a failed build that names it, its work pushed."""
    bare = make_remote(tmp_path)
    name = "libwidget.so.3" if how == "outlink" else TEST
    agent = agent_command(tmp_path, f"missing-own-via:{how}:{name}", "build")
    status, text = run_worker(tmp_path / "job", _brief(bare, agent))
    result = json.loads(text)
    if waits:
        assert status == 0, text
        assert result["outcome"] == "missing-dependency", result
        assert result["need"].endswith("/vendor/libwidget.so.3")
        assert remote_head(bare, BRANCH) is None  # waiting pushes nothing (G3)
    else:
        assert status == 1, text
        assert result["outcome"] == "failed", result
        assert f"need is inside the clone: write {TEST}" in result["reason"]
        assert result["pushed"] == remote_head(bare, BRANCH)
    assert len(_runs(tmp_path)) == 1


# sy-build-own-clone-need: whether the need is in the clone is decided in the agent container,
# where the agent's paths and links exist, and sealed with its answer; push uses that.


def _sentinel(job: pathlib.Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((job / "work" / "agent-done").read_text())
    return loaded


def _gone(path: pathlib.Path) -> Any:
    """What push's container lacks: the agent's private link, gone before push starts."""

    def drop(_root: pathlib.Path) -> None:
        path.unlink()

    return drop


def _as_older_image(path: pathlib.Path) -> Any:
    """The private link gone, and the sentinel sealed as an agent image from before the
    classification seals it: status, answer and stats, under the same key."""

    def reseal(root: pathlib.Path) -> None:
        from sortyard.services import worker as entry

        path.unlink()
        sentinel = root / "work" / "agent-done"
        sealed = json.loads(sentinel.read_text())
        assert "need" in sealed  # what this image seals, taken out
        sealed.pop("need")
        key = (root / "verify" / "agent-key").read_text()
        stats = sealed.get("stats")
        sealed["digest"] = entry._digest(key, sealed["status"], sealed["answer"], stats)
        sentinel.write_text(json.dumps(sealed))

    return reseal


def test_a_need_through_an_agent_private_link_is_own_as_the_agent_container_saw_it(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1. The agent names data:<its /tmp link>, a link to the missing acceptance test in
    its clone; push's container has no such link. The sealed result says own, and push pushes
    the build's commits and reports "need is inside the clone" instead of waiting."""
    bare = make_remote(tmp_path)
    agent = agent_command(tmp_path, f"missing-own-via:private:{TEST}", "build")
    job = tmp_path / "job"
    between = _gone(tmp_path / "agent-private")
    status, text = run_worker(job, _brief(bare, agent), between=between)
    result = json.loads(text)
    assert status == 1, text
    assert result["outcome"] == "failed", result
    assert f"need is inside the clone: write {TEST}" in result["reason"]
    assert result["pushed"] == remote_head(bare, BRANCH)
    assert "first.txt" in _shown(bare, result["pushed"])
    sealed = _sentinel(job)["need"]
    assert sealed == {"need": f"data:{tmp_path / 'agent-private'}", "own": TEST}


def test_a_clone_link_to_a_system_directory_is_classified_outside_and_waits(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2. vendor -> a system directory, need data:<clone>/vendor/lib.so: the agent
    container classifies it outside, and the item waits, as today."""
    bare = make_remote(tmp_path)
    agent = agent_command(tmp_path, "missing-own-via:outlink:lib.so", "build")
    job = tmp_path / "job"
    status, text = run_worker(job, _brief(bare, agent))
    result = json.loads(text)
    assert status == 0, text
    assert result["outcome"] == "missing-dependency", result
    assert result["need"].endswith("/vendor/lib.so")
    assert remote_head(bare, BRANCH) is None
    assert _sentinel(job)["need"]["own"] is None


def test_a_sealed_result_without_a_classification_falls_back_to_resolving_in_push(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 3. A sealed result with no classification (an older agent image): push resolves the
    need itself, as before. The agent-private link is gone in push's container, so the need is
    outside there, and the item waits."""
    bare = make_remote(tmp_path)
    agent = agent_command(tmp_path, f"missing-own-via:private:{TEST}", "build")
    job = tmp_path / "job"
    between = _as_older_image(tmp_path / "agent-private")
    status, text = run_worker(job, _brief(bare, agent), between=between)
    result = json.loads(text)
    assert status == 0, text
    assert result["outcome"] == "missing-dependency", result
    assert remote_head(bare, BRANCH) is None
