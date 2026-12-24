"""Acceptance (sy-command-restart-from-results): a restarted command goes on from the results the
try before it had saved.

Through the API and the kernel service, on the runtime harness, as tests/test_command_runs.py: the
item's Jobs run the worker's real entry point against a git remote on disk, `push` beside the
command wherever a snapshot matters. Only the time between two snapshots is shortened.

- CASE 1. A command stopped at its limit is restarted and finds the files its first try had written.
- CASE 2. A try whose pod is lost in the middle leaves its last snapshot on its branch, and the
  restart begins with it.
- CASE 3. A snapshot holds no file with a secret, and one that fails does not stop the command.
- CASE 4. When the earlier results cannot be read the command does not start; restart with fresh
  starts empty.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import time
from typing import Any

import pytest

from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
from tests.test_command_runs import (
    KEY_VALUE,
    LAB,
    admit,
    brief_of,
    command,
    ended,
    experiment,
    follow,
    job_of,
    on_branch,
    results_branches,
    seeded,
    until,
)
from tests.worker_harness import git, remote_head, run_command_job

#: A program that goes on: one line for each of its five steps, each naming the try that did it.
#: The tries it is told to hang in wait after their third step (or at once, when it is done).
STEPS = """
import pathlib, sys, time

tries, hangs = pathlib.Path(sys.argv[1]), int(sys.argv[2])
number = len(tries.read_text().split()) + 1 if tries.exists() else 1
with tries.open("a") as file:
    file.write(f"{number}\\n")
steps = pathlib.Path("out/steps.txt")
steps.parent.mkdir(exist_ok=True)
done = len(steps.read_text().splitlines()) if steps.exists() else 0
for step in range(done, 5):
    if number <= hangs and step == 3:
        time.sleep(600)
    with steps.open("a") as file:
        file.write(f"step {step} by try {number}\\n")
"""
FIRST_THREE = [f"step {step} by try 1" for step in range(3)]


def snapshots_every(tmp_path: pathlib.Path, patch: pytest.MonkeyPatch, seconds: float) -> None:
    """The worker's own processes take a snapshot every `seconds`."""
    made = tmp_path / "often"
    made.mkdir()
    (made / "sitecustomize.py").write_text(
        "import sys\n"
        "if sys.orig_argv[-2:] == ['sortyard.services.worker', 'push']:\n"
        "    from sortyard.services import command_run\n"
        f"    command_run.SNAPSHOT_SECONDS = {seconds}\n"
    )
    known = [str(made), *filter(None, [os.environ.get("PYTHONPATH")])]
    patch.setenv("PYTHONPATH", os.pathsep.join(known))


def steps(w: World, branch: str) -> list[str]:
    return on_branch(w, branch).get("out/steps.txt", "").splitlines()


def tried(path: pathlib.Path) -> int:
    return len(path.read_text().split()) if path.exists() else 0


async def restarted(w: World, service: Service, item: str, **more: Any) -> None:
    """A person restarts the item, and its next try begins."""
    runs = w.path(item).count("running")
    body = {"answer": "restart", "reason": "go on", **more}
    asked = w.api.ws("POST", f"/items/{item}/requests", "admin", body)
    assert asked.status == 202, asked.body
    await drive(w, service, lambda: w.path(item).count("running") == runs + 1, "another try")


@requires_postgres
def test_a_command_stopped_at_its_limit_goes_on_from_its_files(tmp_path: pathlib.Path) -> None:
    """CASE 1."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            commit = experiment(w)
            tries = tmp_path / "tries"
            service = Service(w)
            try:
                spec = command(argv=["python3", "-c", STEPS, str(tries), "1"], limit=1)
                assert (await admit(w, "LONG-1", spec)).status == 201
                await until(w, service, "LONG-1", "escalated")
                first = ended(w, "LONG-1")["results_branch"]
                assert steps(w, first) == FIRST_THREE
                at = remote_head(w.bare, first)
                await restarted(w, service, "LONG-1")
                await until(w, service, "LONG-1", "delivered")
            finally:
                await service.kill()
            detail = ended(w, "LONG-1")
            assert tried(tries) == 2 and detail["results_branch"] != first
            assert steps(w, detail["results_branch"]) == [
                *FIRST_THREE,
                "step 3 by try 2",
                "step 4 by try 2",
            ]
            assert remote_head(w.bare, first) == at  # the first try's own branch is left alone
            changed = git("diff", "--name-only", commit, detail["results_commit"], cwd=w.bare)
            assert changed.split() == ["out/steps.txt"]

    asyncio.run(scenario())


@requires_postgres
def test_a_try_whose_pod_is_lost_hands_on_its_last_snapshot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CASE 2: and a second try lost as soon as it began hands on what it was given."""
    snapshots_every(tmp_path, monkeypatch, 0.3)

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            tries = tmp_path / "tries"

            late = time.monotonic() + 40  # with no snapshot by then the pod is lost all the same

            def saved() -> bool:
                found = results_branches(w.bare)
                known = bool(found) and steps(w, found[0]) == FIRST_THREE
                return known or time.monotonic() > late

            w.lost["LOST-1"] = [saved, lambda: tried(tries) == 2]
            service = Service(w)
            try:
                spec = command(argv=["python3", "-c", STEPS, str(tries), "2"])
                assert (await admit(w, "LOST-1", spec)).status == 201
                for number in (1, 2):
                    await until(w, service, "LOST-1", "escalated")
                    assert len(results_branches(w.bare)) == number == tried(tries)
                    await restarted(w, service, "LOST-1")
                await until(w, service, "LOST-1", "delivered")
            finally:
                await service.kill()
            assert steps(w, ended(w, "LOST-1")["results_branch"]) == [
                *FIRST_THREE,
                "step 3 by try 3",
                "step 4 by try 3",
            ]

    asyncio.run(scenario())


#: Saves a file, one with its key and one with the first part of it; then the remote refuses
#: every push for a while; then it takes them again.
REFUSED = """
import os, pathlib, subprocess, sys, time

bare, out = pathlib.Path(sys.argv[1]), pathlib.Path("out")
key = os.environ["WAREHOUSE_KEY"]

def until_saved(name):
    for _ in range(300):
        tips = subprocess.run(["git", "branch", "--list", "sortyard-*", "--format=%(refname)"],
                              cwd=bare, capture_output=True, text=True).stdout.split()
        if any(subprocess.run(["git", "cat-file", "-e", f"{tip}:out/{name}"], cwd=bare,
                              capture_output=True).returncode == 0 for tip in tips):
            return
        time.sleep(0.1)
    sys.exit(f"{name} was never saved")

out.mkdir()
(out / "key.txt").write_text(f"key: {key}\\n")
(out / "half.txt").write_text(f"key: {key[:12]}")
(out / "first.txt").write_text("first")
until_saved("first.txt")
(out / "half.txt").unlink()
hook = bare / "hooks" / "update"
hook.parent.mkdir(exist_ok=True)
hook.write_text("#!/bin/sh\\necho refused >> refused\\nexit 1\\n")
hook.chmod(0o755)
(out / "second.txt").write_text("second")
while not (bare / "refused").exists():
    time.sleep(0.1)
hook.unlink()
until_saved("second.txt")
(out / "last.txt").write_text("last")
"""


def test_a_snapshot_holds_no_secret_and_one_that_fails_stops_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CASE 3."""
    snapshots_every(tmp_path, monkeypatch, 0.3)
    bare, commit = seeded(tmp_path)
    job = job_of(["python3", "-c", REFUSED, str(bare)], ("WAREHOUSE_KEY",))
    lines: list[str] = []
    status, text = run_command_job(
        tmp_path / "job",
        brief_of(bare, commit),
        job,
        lambda name, key: KEY_VALUE,
        forward=lambda step, line: lines.append(line),
        beside=True,
    )
    result = json.loads(text)
    assert (status, result["outcome"], result["exit_code"]) == (0, "completed", 0), (text, lines)
    branch = result["results_branch"]
    kept = git("ls-tree", "-r", "--name-only", branch, "out/", cwd=bare).split()
    assert kept == ["out/first.txt", "out/last.txt", "out/second.txt"]
    commits = git("rev-list", f"{commit}..{branch}", cwd=bare).split()
    assert len(commits) >= 4  # as it was opened, two snapshots at least, and the end
    for each in commits:
        names = git("ls-tree", "-r", "--name-only", each, cwd=bare).split()
        assert not {"out/key.txt", "out/half.txt"} & set(names), names
    said = "".join(lines)
    assert "a snapshot of the results failed and was skipped\n" in said
    assert "a snapshot of the results was saved; left out: 2 (credential)\n" in said
    assert KEY_VALUE not in said and "key.txt" not in said


@requires_postgres
def test_a_command_whose_earlier_results_cannot_be_read_waits_for_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 4."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            tries = tmp_path / "tries"
            script = (
                f'echo x >> "{tries}"; test -e out/kept && exit 0; mkdir -p out; echo x > out/kept;'
                f' test "$(wc -l < "{tries}")" -gt 1 || exit 3'
            )
            service = Service(w)
            try:
                spec = command(argv=["sh", "-c", script])
                assert (await admit(w, "GONE-1", spec)).status == 201
                await until(w, service, "GONE-1", "escalated")
                first = ended(w, "GONE-1")["results_branch"]
                refs = ("update-ref", "-d", f"refs/heads/{first}")
                subprocess.run(["git", *refs], cwd=w.bare, check=True)
                for _ in range(2):  # not once forgotten: restarted again, it still says so
                    await restarted(w, service, "GONE-1")
                    await until(w, service, "GONE-1", "escalated")
                    why = ended(w, "GONE-1")["not_run"]
                    assert first in why and "could not be read" in why and "fresh: true" in why
                    question = w.api.ws("GET", "/items/GONE-1", "viewer").body["question"]
                    assert question["answers"] == ["restart", "withdraw", "wait"], question
                    assert tried(tries) == 1 and results_branches(w.bare) == []
                for wrong in ({"answer": "withdraw", "fresh": True}, {"fresh": "yes"}):
                    body = {"answer": "restart", "reason": "x", **wrong}
                    refused = w.api.ws("POST", "/items/GONE-1/requests", "admin", body)
                    assert refused.status == 422, refused.body
                await restarted(w, service, "GONE-1", fresh=True)
                await until(w, service, "GONE-1", "delivered")
            finally:
                await service.kill()
            assert tried(tries) == 2  # it began empty: only then does it write the file again
            assert on_branch(w, ended(w, "GONE-1")["results_branch"]) == {"out/kept": "x"}

    asyncio.run(scenario())


def test_what_is_handed_on_is_the_folder_as_it_was(tmp_path: pathlib.Path) -> None:
    """Whatever the repository's attributes would make of its bytes, and in place of the folder
    the commit itself has; a program that leaves nothing of it leaves nothing on its branch."""
    bare, _ = seeded(tmp_path)
    seed = tmp_path / "with-out"
    git("clone", "--quiet", str(bare), str(seed), cwd=tmp_path)
    (seed / ".gitattributes").write_text("* text eol=crlf\n")
    (seed / "out").mkdir()
    (seed / "out" / "theirs.txt").write_text("theirs\n")
    git("add", ".", cwd=seed)
    git("commit", "--quiet", "-m", "out", cwd=seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=seed)
    commit = str(remote_head(bare, "main"))
    write = "rm -r out; mkdir -p out/a; printf 'a\\nb\\r\\n\\377' > out/a/b; chmod +x out/a/b"
    check = "test ! -e out/theirs.txt && test -x out/a/b && cksum < out/a/b && rm -r out"
    reports, printed = list[dict[str, Any]](), list[str]()
    for name, script in (("one", f"{write}; cksum < out/a/b"), ("two", check)):
        brief = brief_of(bare, commit)
        if reports:
            was = reports[0]
            earlier = {"branch": was["results_branch"], "commit": was["results_commit"]}
            brief["earlier"] = {**earlier, "tip": False}
        job = job_of(["sh", "-c", script])
        _, text = run_command_job(
            tmp_path / name,
            brief,
            job,
            lambda name, key: "",
            forward=lambda step, line: printed.append(line) if step == "agent" else None,
        )
        reports.append(json.loads(text))
        assert reports[-1]["outcome"] == "completed", text
    first, second = (line for line in printed if line.strip().endswith(" 6"))
    assert first == second
    tip = reports[1]["results_commit"]
    assert git("diff", "--name-only", commit, tip, cwd=bare).split() == ["out/theirs.txt"]
    assert git("ls-tree", "-r", "--name-only", f"{tip}^", "out/", cwd=bare).split() == ["out/a/b"]
