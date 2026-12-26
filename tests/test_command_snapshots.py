"""Acceptance (sy-command-snapshots): a command's results are saved while it runs.

On the runtime harness and the worker's real entry point, as tests/test_command_runs_resume.py; the
command's container and push run beside each other, as in a pod, and push's clock runs fast, so its
fifteen minutes pass in seconds.

- CASE 1. A try whose pod is deleted in the middle leaves its last snapshot on its branch, and the
  restart begins with it.
- CASE 2. A snapshot holds no file with a secret, and a snapshot that fails does not stop the
  command.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tests.pg import requires_postgres
from tests.runtime_harness import Service, world
from tests.test_command_runs import (
    KEY_VALUE,
    LAB,
    THEIRS,
    admit,
    assert_opened,
    brief_of,
    command,
    ended,
    experiment,
    follow,
    job_of,
    patched,
    results_branches,
    seeded,
    until,
)
from tests.test_command_runs_resume import FIRST_THREE, STEPS, restarted, steps, tried
from tests.worker_harness import git, remote_head, run_command_job

#: How much faster push's clock runs: its 15 minutes are 5 seconds.
FAST = "real = time.monotonic\ntime.monotonic = lambda: real() * 180\n"
#: The longest a test waits for the next thing push is to do, in seconds: each comes within about
#: 10. Short of the command's own limit of a minute, and so that where push saves no snapshot (the
#: base this file must fail on, I123) every test fails soon: the whole file has 15 minutes there.
PATIENCE = 30.0
#: How long the remote hangs in a push, in seconds: far longer than push lets a snapshot take.
HANGS = 60
SAVED, NOTHING_NEW = "were saved to their branch", "nothing new in them"
FAILED = "a snapshot of the results failed and was skipped"


@pytest.fixture(autouse=True)
def fast(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patched(tmp_path, monkeypatch, "push", FAST)


@requires_postgres
def test_a_try_whose_pod_is_deleted_hands_on_its_last_snapshot(tmp_path: pathlib.Path) -> None:
    """CASE 1."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            tries, until_then = tmp_path / "tries", time.monotonic() + 2 * PATIENCE

            def saved() -> bool:
                found = [steps(w, branch) for branch in results_branches(w.bare)]
                return found == [FIRST_THREE] or time.monotonic() > until_then

            w.deleted["CUT-1"] = saved
            service = Service(w)
            try:
                spec = command(argv=["python3", "-c", STEPS, str(tries), "1"])
                assert (await admit(w, "CUT-1", spec)).status == 201
                await until(w, service, "CUT-1", "escalated")
                (first,) = results_branches(w.bare)
                assert steps(w, first) == FIRST_THREE
                at = remote_head(w.bare, first)
                w.deleted.clear()
                await restarted(w, service, "CUT-1")
                await until(w, service, "CUT-1", "delivered")
            finally:
                await service.kill()
            assert tried(tries) == 2
            assert steps(w, ended(w, "CUT-1")["results_branch"]) == [
                *FIRST_THREE,
                "step 3 by try 2",
                "step 4 by try 2",
            ]
            assert remote_head(w.bare, first) == at

    asyncio.run(scenario())


class Run:
    """One Job whose command is the shell `script`, with `play` beside it: a generator that yields
    what it waits for, and may do anything between."""

    def __init__(
        self, tmp_path: pathlib.Path, script: str, play: Callable[[Run], Iterator[Any]]
    ) -> None:
        self.bare, self.commit = seeded(tmp_path)
        self.go, self.work = tmp_path / "go-on", tmp_path / "job" / "work"
        self.lines: list[str] = []
        self._play = play(self)
        self._wanted: Callable[[], bool] = lambda: True
        self._until = time.monotonic() + PATIENCE
        wait = f'while ! [ -e "{self.go}" ]; do sleep 0.05; done'
        status, text = run_command_job(
            tmp_path / "job",
            brief_of(self.bare, self.commit),
            job_of(["sh", "-c", script.format(wait=wait)], ("WAREHOUSE_KEY",)),
            lambda name, key: KEY_VALUE,
            forward=lambda step, line: self.lines.append(line),
            deleted=self._turn,
        )
        assert status == 0, text
        self.result: dict[str, Any] = json.loads(text)
        assert next(self._play, "over") == "over", self.lines

    def _turn(self) -> bool:
        if self._wanted():
            self._wanted = next(self._play, lambda: False)
            self._until = time.monotonic() + PATIENCE
        elif time.monotonic() > self._until and not self.go.exists():
            raise AssertionError(f"push did not do what was waited for: {self.lines}")
        return False

    def said(self, words: str, times: int = 1) -> Callable[[], bool]:
        return lambda: sum(words in line for line in self.lines) >= times

    def out(self) -> pathlib.Path:
        return self.work / "clone" / "out"

    def files(self, at: str) -> dict[str, str]:
        listed = git("ls-tree", "-r", "--name-only", at, "out/", cwd=self.bare).splitlines()
        return {name: git("show", f"{at}:{name}", cwd=self.bare) for name in listed}

    def branch(self) -> str:
        (branch,) = results_branches(self.bare)
        return branch


def refusing(bare: pathlib.Path, script: str) -> pathlib.Path:
    """The remote runs `script` before it takes a push."""
    hook = bare / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{script}\n")
    hook.chmod(0o755)
    return hook


def test_a_snapshot_holds_no_secret_and_one_that_fails_stops_nothing(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2. Each snapshot, and then the results, is the one commit on "Run started"."""
    seen: list[str] = []

    def play(run: Run) -> Iterator[Callable[[], bool]]:
        yield run.said(SAVED)
        branch = run.branch()
        seen.append(str(remote_head(run.bare, branch)))
        assert run.files(branch) == {"out/log": "one"}
        assert_opened(run.bare, f"{branch}^", run.commit)
        message = git("log", "-1", "--format=%B", branch, cwd=run.bare)
        for name in ("key", "part", "token"):
            assert f'- "out/{name}" (credential)' in message, message
        hook = refusing(run.bare, "exit 1")
        with (run.out() / "log").open("a") as log:
            log.write("two\n")
        yield run.said(FAILED)
        assert remote_head(run.bare, branch) == seen[0]
        hook.unlink()
        yield run.said(SAVED, 2)
        assert run.files(branch) == {"out/log": "one\ntwo"}
        assert_opened(run.bare, f"{branch}^", run.commit)
        seen.append(str(remote_head(run.bare, branch)))
        yield run.said(NOTHING_NEW)
        assert remote_head(run.bare, branch) == seen[1]
        run.go.touch()

    token = "ghp_" + "a1B2" * 9
    run = Run(
        tmp_path,
        'mkdir out; echo one > out/log; echo "$WAREHOUSE_KEY" > out/key;'
        f" printf 'x {KEY_VALUE[:9]}' > out/part; echo {token} > out/token;"
        " {wait}; echo three >> out/log",
        play,
    )
    assert (run.result["outcome"], run.result["exit_code"]) == ("completed", 0), run.lines
    branch = run.branch()
    assert run.result["results_branch"] == branch
    assert run.result["results_commit"] == remote_head(run.bare, branch)
    assert run.files(branch)["out/log"] == "one\ntwo\nthree"
    assert_opened(run.bare, f"{branch}^", run.commit)
    said = "".join(run.lines)
    assert KEY_VALUE not in said and "out/" not in said
    assert not list((tmp_path / "job" / "state").glob("snapshot-*"))


def test_a_folder_removed_after_a_snapshot_is_gone_from_the_results(tmp_path: pathlib.Path) -> None:
    def play(run: Run) -> Iterator[Callable[[], bool]]:
        yield run.said(SAVED)
        assert run.files(run.branch()) == {"out/x": "x"}
        run.go.touch()

    run = Run(tmp_path, "mkdir out; echo x > out/x; {wait}; rm -r out", play)
    assert run.result["outcome"] == "completed"
    assert run.result["results_branch"] == run.branch() and run.files(run.branch()) == {}


def by_hook(run: Run) -> Callable[[], object]:
    """The remote takes the push and says no, now and at the end."""
    refusing(run.bare, "exit 1")
    return lambda: None


def by_lock(run: Run) -> Callable[[], object]:
    """The remote cannot move the branch: another writer holds it, now and at the end."""
    (run.bare / "refs" / "heads" / f"{run.branch()}.lock").touch()
    return lambda: None


def before_it_is_sent(run: Run) -> Callable[[], object]:
    """The remote does not answer at all, as one that lets no one write; back for the test."""
    away = run.bare.with_name("away")
    run.bare.rename(away)
    return lambda: away.rename(run.bare)


@pytest.mark.parametrize("refuse", [by_hook, by_lock, before_it_is_sent])
def test_a_refused_snapshot_asks_no_push_of_a_run_without_results(
    tmp_path: pathlib.Path, refuse: Callable[[Run], Callable[[], object]]
) -> None:
    """CASE 2. The run ends as it would have with no snapshot tried: its branch at "Run started"."""
    after: list[Callable[[], object]] = []

    def play(run: Run) -> Iterator[Callable[[], bool]]:
        after.append(refuse(run))
        yield run.said(FAILED, 2)
        run.go.touch()

    run = Run(tmp_path, "mkdir out; echo x > out/x; {wait}; rm -r out", _once_running(play))
    after[0]()
    assert not run.said(SAVED)()
    assert (run.result["outcome"], run.result["exit_code"]) == ("completed", 0), run.lines
    assert "results_branch" not in run.result and "reason" not in run.result
    assert_opened(run.bare, run.branch(), run.commit)


def test_a_snapshot_refused_after_one_was_saved_leaves_that_one_to_be_replaced(
    tmp_path: pathlib.Path,
) -> None:
    def play(run: Run) -> Iterator[Callable[[], bool]]:
        yield run.said(SAVED)
        hook = refusing(run.bare, "exit 1")
        (run.out() / "x").write_text("y\n")
        yield run.said(FAILED)
        hook.unlink()
        run.go.touch()

    run = Run(tmp_path, "mkdir out; echo x > out/x; {wait}; rm -r out", play)
    assert run.result["outcome"] == "completed"
    assert run.result["results_branch"] == run.branch() and run.files(run.branch()) == {}


def test_a_snapshot_stopped_as_it_was_pushed_is_replaced_by_a_run_without_results(
    tmp_path: pathlib.Path,
) -> None:
    """It may land after the end, so a commit with no results is put where it would go."""

    def play(run: Run) -> Iterator[Callable[[], bool]]:
        hung = tmp_path / "hung"
        hook = refusing(run.bare, f'touch "{hung}"; exec sleep {HANGS}')
        yield hung.exists
        hook.unlink()
        run.go.touch()

    run = Run(tmp_path, "mkdir out; echo x > out/x; {wait}; rm -r out", _once_running(play))
    assert run.said("skipped: the command has ended")(), run.lines
    assert run.result["outcome"] == "completed"
    assert run.result["results_branch"] == run.branch() and run.files(run.branch()) == {}
    assert_opened(run.bare, f"{run.branch()}^", run.commit)


def test_a_snapshot_that_hangs_holds_back_neither_the_next_nor_the_end(
    tmp_path: pathlib.Path,
) -> None:
    def play(run: Run) -> Iterator[Callable[[], bool]]:
        hung = tmp_path / "hung"
        hook = refusing(run.bare, f'echo x >> "{hung}"; exec sleep {HANGS}')
        yield run.said("skipped: it took too long")
        yield lambda: len(hung.read_text().split()) == 2  # the next one is under way
        hook.unlink()
        run.go.touch()

    # The branch is made before the hook is there: the command waits, and so does the play, for it.
    run = Run(tmp_path, "mkdir out; echo x > out/x; {wait}", _once_running(play))
    assert run.said("skipped: the command has ended")(), run.lines
    assert run.result["outcome"] == "completed" and run.files(run.branch()) == {"out/x": "x"}


def _once_running(
    play: Callable[[Run], Iterator[Callable[[], bool]]],
) -> Callable[[Run], Iterator[Callable[[], bool]]]:
    def begins(run: Run) -> Iterator[Callable[[], bool]]:
        yield lambda: (run.out() / "x").exists()
        yield from play(run)

    return begins


def test_a_branch_someone_moved_is_not_replaced_by_a_snapshot(tmp_path: pathlib.Path) -> None:
    def moved(run: Run) -> Iterator[Callable[[], bool]]:
        yield run.said(SAVED)
        move = f"git update-ref refs/heads/{run.branch()} {THEIRS}"
        subprocess.run(["sh", "-c", move], cwd=run.bare, check=True)
        (run.out() / "x").write_text("y\n")
        yield run.said(FAILED)
        run.go.touch()

    run = Run(tmp_path, "mkdir out; echo x > out/x; {wait}", moved)
    mine, other = results_branches(run.bare)
    assert git("log", "-1", "--format=%s", mine, cwd=run.bare) == "theirs"
    assert run.result["results_branch"] == other == f"{mine}-r"
    assert run.files(other) == {"out/x": "y"}
