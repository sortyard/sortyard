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

from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive, spec, world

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
            assert second.startswith(first), "the answer follows the whole brief"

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
