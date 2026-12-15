"""Acceptance (sy-build-own-clone-not-dependency): a build never waits on a file in its own clone.

A build reported missing-dependency on `data:/work/clone/tests/...`, the spec's own acceptance
test that it was to write, and its item waited 2h+. Now the worker answers such a need once, in
the same Job, that the file is the build's to write, and the item goes on; a need outside the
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
def test_a_missing_file_in_its_own_clone_is_answered_once_in_the_same_job_and_the_item_goes_on(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1 and CASE 3. The builder reports missing-dependency on data:<its clone>/<the spec's
    acceptance test>. The worker answers it once, in the same Job, that the file is its to
    write; the builder writes it, the work is pushed, and the item merges without waiting."""

    async def scenario() -> None:
        actions = {"build": f"missing-own:{TEST}"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            assert w.admit("OWN").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("OWN") == "merged", "OWN merged")
            finally:
                await service.kill()
            path = w.path("OWN")
            assert "waiting" not in path, path
            builds = [b for b in w.ran if b["item"] == "OWN" and b["mode"] == "build"]
            assert len(builds) == 1, "the answer came in the same Job"
            # CASE 3: the build brief says the spec's acceptance test files are the build's.
            text = builds[0]["text"]
            assert "Acceptance test files named in the spec are written by the build" in text
            # CASE 1: answered once, with the file named as its to write.
            first, second = _runs(tmp_path)
            assert "is yours to write" not in first
            assert "is yours to write" in second and TEST in second
            assert "the acceptance test the spec names" in second
            assert second.startswith(first.rsplit("\nYour deadline:", 1)[0])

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


def test_the_deadline_stays_the_last_line_of_the_answered_brief(tmp_path: pathlib.Path) -> None:
    """CASE 1 (R6): the brief of the run told the file is its to write still ends on its
    deadline, as the first run's did."""
    bare = make_remote(tmp_path)
    agent = agent_command(tmp_path, f"missing-own:{TEST}", "build")
    status, text = run_worker(tmp_path / "job", _brief(bare, agent, agent_seconds=600))
    assert status == 0, text
    assert json.loads(text)["outcome"] == "built"
    first, second = _runs(tmp_path)
    for told in (first, second):
        assert told.rstrip("\n").splitlines()[-1].startswith("Your deadline: ")
        assert told.count("Your deadline: ") == 1
    assert "is yours to write" in second.rsplit("Your deadline: ", 1)[0]


def test_a_second_run_out_of_capacity_keeps_the_first_runs_checked_commits(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1 (R5): the first run committed (its guard ran: it exited 0) and named its own file;
    told to write it, the second run runs out of capacity. The first run's head is pushed; what
    the second committed after it, which no guard checked, is not."""
    bare = make_remote(tmp_path)
    agent = agent_command(tmp_path, f"missing-own-via:capacity:{TEST}", "build")
    status, text = run_worker(tmp_path / "job", _brief(bare, agent))
    assert status == 0, text
    result = json.loads(text)
    assert result["outcome"] == "built", result
    head = remote_head(bare, BRANCH)
    assert head is not None and result["pushed"] == head
    files = _shown(bare, head)
    assert "first.txt" in files and "second.txt" not in files
    assert len(_runs(tmp_path)) == 2


@pytest.mark.parametrize(
    ("how", "waits"),
    [("outlink", True), ("inlink", False)],
)
def test_where_the_need_resolves_decides_not_its_text(
    tmp_path: pathlib.Path, how: str, waits: bool
) -> None:
    """CASE 1 and CASE 2: a need under a link in the clone to a directory outside it (a vendor
    link to a system library) is outside, and waits; a need that reaches the clone through a link
    outside it is the build's own file, and is answered once."""
    bare = make_remote(tmp_path)
    name = "libwidget.so.3" if how == "outlink" else TEST
    agent = agent_command(tmp_path, f"missing-own-via:{how}:{name}", "build")
    status, text = run_worker(tmp_path / "job", _brief(bare, agent))
    assert status == 0, text
    result = json.loads(text)
    if waits:
        assert result["outcome"] == "missing-dependency", result
        assert result["need"].endswith("/vendor/libwidget.so.3")
        assert len(_runs(tmp_path)) == 1
        assert remote_head(bare, BRANCH) is None
    else:
        assert result["outcome"] == "built", result
        assert len(_runs(tmp_path)) == 2
        assert TEST in _shown(bare, str(remote_head(bare, BRANCH)))
