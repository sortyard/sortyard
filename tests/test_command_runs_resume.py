"""Acceptance (sy-command-restart-from-results): a restarted command goes on from the results the
try before it had saved.

Through the API and the kernel service, on the runtime harness, as tests/test_command_runs.py: the
item's Jobs run the worker's real entry point against a git remote on disk.

- CASE 1. A command stopped at its limit is restarted and finds the files its first try had written.
- CASE 2. When the earlier results cannot be read the command does not start; restart with fresh
  starts empty.

And the edges of the two: the branch of a try that never reported, changed by someone; results that
hold a credential; a results folder a try removed; files left out of the results; a pod told to end
while they are fetched; a try whose Job had more than one pod.
"""

from __future__ import annotations

import asyncio
import copy
import json
import pathlib
import subprocess
from collections.abc import Callable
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
    patched,
    reports,
    results_branches,
    seeded,
    until,
)
from tests.worker_harness import git, remote_head, run_command_job

#: A program that goes on: one line for each of its five steps, each naming the try that did it.
#: Those it is told to hang in wait after their third step.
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
def test_a_try_whose_pod_is_lost_hands_on_what_it_was_given(tmp_path: pathlib.Path) -> None:
    """Its branch is known by the name `clone` gave it: the try after it goes on from there."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            tries = tmp_path / "tries"
            script = (
                f'echo x >> "{tries}"; mkdir -p out; echo x >> out/n; test $(wc -l < out/n) = 2'
            )
            service = Service(w)
            try:
                assert (await admit(w, "LOST-1", command(argv=["sh", "-c", script]))).status == 201
                await until(w, service, "LOST-1", "escalated")
                w.lost.add("LOST-1")
                await restarted(w, service, "LOST-1")
                await until(w, service, "LOST-1", "escalated")
                assert len(results_branches(w.bare)) == 2 == tried(tries)
                w.lost.clear()
                await restarted(w, service, "LOST-1")
                await until(w, service, "LOST-1", "delivered")
            finally:
                await service.kill()
            assert tried(tries) == 3  # one line of the first try's, and its own: none of the lost
            assert on_branch(w, ended(w, "LOST-1")["results_branch"]) == {"out/n": "x\nx"}

    asyncio.run(scenario())


@requires_postgres
def test_a_command_whose_earlier_results_cannot_be_read_waits_for_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            tries = tmp_path / "tries"
            # Each start says what it finds in the results folder, before it writes there.
            script = (
                f'found="$(ls -A out 2>/dev/null)"; echo "found:$found" >> "{tries}"; mkdir -p out;'
                ' echo "found:$found" > out/start; test "$found" || { echo x > out/kept; exit 3; }'
            )
            over = ("escalated", "delivered")
            service = Service(w)
            try:
                spec = command(argv=["sh", "-c", script])
                assert (await admit(w, "GONE-1", spec)).status == 201
                await until(w, service, "GONE-1", "escalated")
                first = ended(w, "GONE-1")["results_branch"]
                saved = str(remote_head(w.bare, first))
                refs = ("update-ref", "-d", f"refs/heads/{first}")
                subprocess.run(["git", *refs], cwd=w.bare, check=True)
                for _ in range(2):  # not once forgotten: restarted again, it still says so
                    await restarted(w, service, "GONE-1")
                    await drive(w, service, lambda: w.states()["GONE-1"] in over, "its end")
                    assert w.states()["GONE-1"] == "escalated"
                    why = ended(w, "GONE-1")["not_run"]
                    assert first in why and "could not be read" in why and "fresh: true" in why
                    question = w.api.ws("GET", "/items/GONE-1", "viewer").body["question"]
                    assert question["answers"] == ["restart", "withdraw", "wait"], question
                    assert tried(tries) == 1 and results_branches(w.bare) == []
                for wrong in ({"answer": "withdraw", "fresh": True}, {"fresh": "yes"}):
                    body = {"answer": "restart", "reason": "x", **wrong}
                    refused = w.api.ws("POST", "/items/GONE-1/requests", "admin", body)
                    assert refused.status == 422, refused.body
                # They can be read again, and still a fresh start finds nothing of them.
                git("update-ref", f"refs/heads/{first}", saved, cwd=w.bare)
                await restarted(w, service, "GONE-1", fresh=True)
                await until(w, service, "GONE-1", "escalated")
                assert tries.read_text().splitlines() == ["found:", "found:"]
                second = ended(w, "GONE-1")["results_branch"]
                assert second != first
                assert on_branch(w, second) == {"out/kept": "x", "out/start": "found:"}
                # A restart that is not fresh does find them: the command tells the two apart.
                await restarted(w, service, "GONE-1")
                await until(w, service, "GONE-1", "delivered")
            finally:
                await service.kill()
            assert tries.read_text().splitlines()[2:] == ["found:kept", "start"]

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
        job = job_of(["sh", "-c", script], earlier=bool(reports))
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


def test_a_results_folder_a_try_removed_is_not_there_for_the_next(tmp_path: pathlib.Path) -> None:
    """The folder the commit itself has, removed by a first try and, written again by the second,
    by the third: neither the checkout nor the branch of the try after it has it back."""
    bare, first = seeded(tmp_path)
    commit = commit_on(bare, first, theirs="theirs")
    git("update-ref", "refs/heads/main", commit, cwd=bare)
    earlier: dict[str, Any] | None = None
    for number, (script, left) in enumerate(
        (
            ("test -e out/theirs && rm -r out; exit 3", ""),
            ("test ! -e out && mkdir out && echo x > out/ours; exit 3", "out/ours"),
            ("test -e out/ours && test ! -e out/theirs && rm -r out; exit 3", ""),
            ("test ! -e out; exit $((3 + $?))", ""),
            ("test ! -e out", ""),
        )
    ):
        root = tmp_path / f"try-{number}"
        if earlier is None:
            _, text = run_command_job(
                root, brief_of(bare, commit), job_of(["sh", "-c", script]), lambda name, key: ""
            )
            report = json.loads(text)
        else:
            _, report, _ = goes_on(root, bare, commit, earlier, script)
        assert report["exit_code"] == (0 if number == 4 else 3), (number, report)
        opened = json.loads((root / "clone-result.json").read_text())
        held = report if "results_commit" in report else opened
        tree = git("ls-tree", "-r", "--name-only", held["results_commit"], "out/", cwd=bare)
        assert tree.strip() == left, number
        earlier = {"branch": held["results_branch"], "commit": held["results_commit"]}
        earlier["tip"] = held is opened


def commit_on(bare: pathlib.Path, *parents: str, said: str = "x", **entries: str) -> str:
    """A commit on `parents` whose tree is the first one's with `out/` holding `entries`, each by
    its name: its text, or "-> x" for a link to x."""
    index = bare / "test-index"
    env = {"GIT_INDEX_FILE": str(index), "GIT_DIR": str(bare), "PATH": "/usr/bin:/bin"}

    def run(*args: str, given: str = "") -> str:
        who = ("-c", "user.name=x", "-c", "user.email=x@x")
        done = subprocess.run(
            ["git", *who, *args], env=env, input=given, text=True, capture_output=True, check=True
        )
        return done.stdout.strip()

    run("read-tree", parents[0])
    for name, text in entries.items():
        mode = "120000" if text.startswith("-> ") else "100644"
        blob = run("hash-object", "-w", "--stdin", given=text.removeprefix("-> "))
        path = "out" if name == "itself" else f"out/{name}"
        run("update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
    tree = run("write-tree")
    index.unlink()
    return run("commit-tree", *(f"-p{parent}" for parent in parents), "-m", said, tree)


def goes_on(
    root: pathlib.Path,
    bare: pathlib.Path,
    commit: str,
    earlier: dict[str, Any],
    script: str,
    secrets: tuple[str, ...] = (),
) -> tuple[int, dict[str, Any], list[str]]:
    """A try that goes on from `earlier`: its exit status, its report and what `clone` printed."""
    printed = list[str]()
    status, text = run_command_job(
        root,
        {**brief_of(bare, commit), "earlier": earlier},
        job_of(["sh", "-c", script], secrets, earlier=True),
        lambda name, key: KEY_VALUE,
        forward=lambda step, line: printed.append(line) if step == "clone" else None,
    )
    return status, json.loads(text), printed


@pytest.mark.parametrize(
    ("tip", "why"),
    [
        ("opened", None),
        ("one commit on", None),
        ("two commits on", "moved"),
        ("a merge", "moved"),
        ("another history", "moved"),
        ("a link", "not-files"),
        ("a link for the folder", "not-files"),
        ("a file for the folder", "not-files"),
    ],
)
def test_the_branch_of_a_try_that_never_reported_is_taken_only_as_its_job_left_it(
    tmp_path: pathlib.Path, tip: str, why: str | None
) -> None:
    bare, commit = seeded(tmp_path)
    opened = commit_on(bare, commit, said="Run started", kept="opened")
    child = commit_on(bare, opened, kept="pushed")
    at = {
        "opened": lambda: opened,
        "one commit on": lambda: child,
        "two commits on": lambda: commit_on(bare, child, kept="theirs"),
        "a merge": lambda: commit_on(bare, opened, commit, kept="theirs"),
        "another history": lambda: commit_on(bare, commit, kept="theirs"),
        "a link": lambda: commit_on(bare, opened, link="-> /etc/passwd"),
        "a link for the folder": lambda: commit_on(bare, commit, said="y", itself="-> /etc"),
        "a file for the folder": lambda: commit_on(bare, commit, said="y", itself="x"),
    }[tip]()
    if tip.endswith("for the folder"):  # the try was opened with no folder
        opened, at = commit, at
    branch = "sortyard-results-RUN-9-0123abcd"
    git("update-ref", f"refs/heads/{branch}", at, cwd=bare)
    earlier = {"branch": branch, "commit": opened, "tip": True}
    ran = tmp_path / "ran"
    script = f'cat out/kept > "{ran}"; test -z "$SORTYARD_EARLIER_LEFT_OUT"'
    status, report, _ = goes_on(tmp_path / "job", bare, commit, earlier, script)
    if why is None:
        assert (status, report["outcome"]) == (0, "completed"), report
        assert ran.read_text() == ("opened" if tip == "opened" else "pushed")
    else:
        assert status == 1 and report["earlier_unread"] == why, report
        assert not ran.exists()
        assert results_branches(bare) == [branch]  # stopped before it made one of its own


TOKEN_SHAPED = "ghp_" + "a1B2" * 9


@pytest.mark.parametrize("tip", [True, False], ids=["unreported", "reported"])
@pytest.mark.parametrize(
    "entries",
    [
        {"kept": f"x {TOKEN_SHAPED}\n"},
        {f"a/{TOKEN_SHAPED}": "x"},
        {"kept": f"\n{KEY_VALUE}\n"},
        {f"a-{KEY_VALUE}": "x"},
    ],
    ids=["in a file", "in a name", "the command's secret in a file", "the same in a name"],
)
def test_earlier_results_that_hold_a_credential_are_on_no_new_branch(
    tmp_path: pathlib.Path, entries: dict[str, str], tip: bool
) -> None:
    """R5: checked before the new try's first commit, so its branch's history never has them."""
    bare, commit = seeded(tmp_path)
    opened = commit_on(bare, commit, said="Run started")
    child = commit_on(bare, opened, **{"n\u00e4me": "fine", **entries})
    branch, ran = "sortyard-results-RUN-9-0123abcd", tmp_path / "ran"
    git("update-ref", f"refs/heads/{branch}", child, cwd=bare)
    earlier = {"branch": branch, "commit": opened if tip else child, "tip": tip}
    status, report, printed = goes_on(
        tmp_path / "job", bare, commit, earlier, f'touch "{ran}"', ("WAREHOUSE_KEY",)
    )
    assert status == 1 and report["earlier_unread"] == "credential", report
    assert not ran.exists() and results_branches(bare) == [branch]
    said = json.dumps(report) + "".join(printed)
    assert TOKEN_SHAPED not in said and KEY_VALUE not in said


def test_earlier_results_are_checked_or_not_taken(tmp_path: pathlib.Path) -> None:
    """With a secret not given to `clone` nothing is taken. What the commit itself has, whatever it
    holds, is on every branch made at it: a try goes on with it."""
    bare, first = seeded(tmp_path)
    commit = commit_on(bare, first, sample=TOKEN_SHAPED)
    git("update-ref", "refs/heads/main", commit, cwd=bare)
    opened = commit_on(bare, commit, said="Run started", kept="x")
    branch = "sortyard-results-RUN-9-0123abcd"
    git("update-ref", f"refs/heads/{branch}", opened, cwd=bare)
    brief = {**brief_of(bare, commit), "earlier": {"branch": branch, "commit": opened, "tip": True}}
    job = job_of(["sh", "-c", "test -e out/kept"], ("WAREHOUSE_KEY",), earlier=True)
    (clone,) = job["spec"]["template"]["spec"]["initContainers"]
    given = clone["env"]
    clone["env"] = [e for e in given if e["name"] != "SORTYARD_CHECK_SECRET_0"]
    status, text = run_command_job(tmp_path / "one", brief, job, lambda name, key: KEY_VALUE)
    assert status == 1 and json.loads(text)["earlier_unread"] == "unread", text
    assert results_branches(bare) == [branch]
    clone["env"] = given
    status, text = run_command_job(tmp_path / "two", brief, job, lambda name, key: KEY_VALUE)
    assert (status, json.loads(text)["outcome"]) == (0, "completed"), text


def test_a_command_is_told_how_many_files_its_earlier_results_lack(tmp_path: pathlib.Path) -> None:
    """By the report, then, after a try that never reported, by its branch: as it was opened or
    with its results on it."""
    from sortyard.lane.worker import earlier_results, worker_acts

    bare, commit = seeded(tmp_path)
    links = "mkdir -p out; echo x > out/x; ln -s x out/a; ln -s x out/b"
    _, text = run_command_job(
        tmp_path / "one", brief_of(bare, commit), job_of(["sh", "-c", links]), lambda n, k: ""
    )
    acts = worker_acts(text)
    assert acts is not None
    earlier = earlier_results(acts["command"])
    assert earlier is not None and earlier["left_out"] == 2
    says = 'echo "$SORTYARD_EARLIER_LEFT_OUT" > out/told'
    _, second, printed = goes_on(tmp_path / "two", bare, commit, earlier, f"{says}; ln -s x out/c")
    assert any("not whole: files left out of them: 2" in line for line in printed), printed
    results = second["results_commit"]
    assert git("show", f"{results}:out/told", cwd=bare) == "2"
    # The second try, had it never reported: before its push, and after it.
    branch = second["results_branch"]
    opened = git("rev-parse", f"{results}^", cwd=bare).strip()
    for at, told in ((results, "1"), (opened, "2")):
        git("update-ref", f"refs/heads/{branch}", at, cwd=bare)
        lost = {"branch": branch, "commit": opened, "tip": True}
        _, third, printed = goes_on(tmp_path / f"three-{told}", bare, commit, lost, says)
        assert any(f"files left out of them: {told}" in line for line in printed), printed
        assert git("show", f"{third['results_commit']}:out/told", cwd=bare) == told


@requires_postgres
def test_a_lost_tries_branch_that_someone_changed_stops_at_a_decision_that_says_why(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            tries = tmp_path / "tries"
            script = f'echo x >> "{tries}"; cat out/kept'
            service = Service(w)
            try:
                w.lost.add("LOST-2")
                assert (await admit(w, "LOST-2", command(argv=["sh", "-c", script]))).status == 201
                await until(w, service, "LOST-2", "escalated")
                w.lost.clear()
                (branch,) = results_branches(w.bare)
                opened = str(remote_head(w.bare, branch))
                pushed = commit_on(w.bare, opened, kept="x")
                for tip, why in (
                    (commit_on(w.bare, pushed, kept="theirs"), "nor one commit on from there"),
                    (commit_on(w.bare, opened, kept="-> /etc/passwd"), "other than regular files"),
                    (commit_on(w.bare, opened, kept=KEY_VALUE), "holds a credential"),
                    (commit_on(w.bare, opened, kept=TOKEN_SHAPED), "holds a credential"),
                ):
                    git("update-ref", f"refs/heads/{branch}", tip, cwd=w.bare)
                    await restarted(w, service, "LOST-2")
                    await until(w, service, "LOST-2", "escalated")
                    said = ended(w, "LOST-2")["not_run"]
                    assert why in said and branch in said and "fresh: true" in said, said
                    assert tried(tries) == 1 and results_branches(w.bare) == [branch]
                git("update-ref", f"refs/heads/{branch}", pushed, cwd=w.bare)
                await restarted(w, service, "LOST-2")
                await until(w, service, "LOST-2", "delivered")
            finally:
                await service.kill()

    asyncio.run(scenario())


@requires_postgres
def test_a_stop_while_the_earlier_results_are_fetched_is_told_as_a_stop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By an eviction, then by the Job's deadline: neither says that the branch cannot be read,
    and the restart after them still goes on from it."""
    code = (
        "real = subprocess.run\n"
        "def run(args, *more, **named):\n"
        "    if 'fetch' in args and any('sortyard-results-' in str(arg) for arg in args):\n"
        "        os.kill(os.getpid(), signal.SIGTERM)\n"
        "    return real(args, *more, **named)\n"
        "subprocess.run = run\n"
    )

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            tries = tmp_path / "tries"
            script = f'echo x >> "{tries}"; test -e out/kept || {{ mkdir out; >out/kept; exit 3; }}'
            service = Service(w)
            try:
                assert (await admit(w, "STOP-1", command(argv=["sh", "-c", script]))).status == 201
                await until(w, service, "STOP-1", "escalated")
                with monkeypatch.context() as patch:
                    patched(tmp_path, patch, "clone", code)
                    for how in ("was told to end", "reached its limit"):
                        if how == "reached its limit":
                            w.overdue.add("STOP-1")
                        await restarted(w, service, "STOP-1")
                        await until(w, service, "STOP-1", "escalated")
                        said = ended(w, "STOP-1")["not_run"]
                        assert how in said and "could not be read" not in said, said
                        assert tried(tries) == 1 and len(results_branches(w.bare)) == 1
                w.overdue.clear()
                await restarted(w, service, "STOP-1")
                await until(w, service, "STOP-1", "delivered")
            finally:
                await service.kill()
            assert tried(tries) == 2

    asyncio.run(scenario())


def second_pod(w: World, name: str, clone: Any, push: Any, *, code: int = 0) -> None:
    """Another pod of the Job `name`, which has ended, its containers' messages those given; with
    no `push` its command never started or, when its `clone` was done, was lost."""
    first = w.cluster._pod_of(name)
    pod = copy.deepcopy(first)
    for key in ("name", "uid"):
        pod["metadata"][key] += "-b"
    said = {"clone": (code if push is None else 0, clone), "push": (code, push)}
    for each in (*pod["status"]["initContainerStatuses"], *pod["status"]["containerStatuses"]):
        status, message = said.get(each["name"], (0, None))
        ended = {"exitCode": status, "reason": "Completed" if status == 0 else "Error"}
        if message is not None:
            ended["message"] = json.dumps(message)
        each["state"] = {"terminated": ended}
    pod["status"]["phase"] = "Failed"
    w.cluster.objects[("pod", pod["metadata"]["name"])] = pod


def beside(w: World, monkeypatch: pytest.MonkeyPatch, add: Callable[[str], None]) -> None:
    """The next Job to end has one more pod by then: `add` makes it."""
    real, done = w.cluster.finish, list[str]()

    def finish(job: str, *args: Any, **named: Any) -> None:
        with w.cluster._lock:
            real(job, *args, **named)
            if not done:
                done.append(job)
                add(job)

    monkeypatch.setattr(w.cluster, "finish", finish)


@requires_postgres
@pytest.mark.parametrize("reported", [True, False], ids=["one reported first", "neither reported"])
def test_a_restart_goes_on_from_the_pod_whose_results_the_item_showed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reported: bool
) -> None:
    """A Job with two pods, each with a checkpoint on a branch of its own: the restart goes on from
    the one the person was shown or, when neither reported, waits for a person."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            commit = experiment(w)
            tries, other = tmp_path / "tries", "sortyard-results-PODS-1-0123abcd"

            def add(name: str) -> None:
                opened = commit_on(w.bare, commit, said="Run started")
                tip = commit_on(w.bare, opened, kept="of the other pod")
                git("update-ref", f"refs/heads/{other}", tip, cwd=w.bare)
                on = {"head": commit, "results_branch": other}
                push = {**on, "outcome": "command-failed", "exit_code": 3, "results_commit": tip}
                cloned = {**on, "outcome": "cloned", "results_commit": opened}
                second_pod(w, name, cloned, push if reported else None)

            beside(w, monkeypatch, add)
            if not reported:
                w.lost.add("PODS-1")
            script = (
                f'cat out/kept >> "{tries}" 2>/dev/null || {{ echo none >> "{tries}"; mkdir -p out;'
                " echo of the first pod > out/kept; exit 3; }"
            )
            service = Service(w)
            try:
                assert (await admit(w, "PODS-1", command(argv=["sh", "-c", script]))).status == 201
                await until(w, service, "PODS-1", "escalated")
                w.lost.clear()
                shown = ended(w, "PODS-1").get("results_branch")
                branches = results_branches(w.bare)
                assert other in branches and len(branches) == 2
                await restarted(w, service, "PODS-1")
                if reported:
                    assert shown in branches and shown != other
                    await until(w, service, "PODS-1", "delivered")
                    assert tries.read_text().splitlines() == ["none", "of the first pod"]
                    return
                await until(w, service, "PODS-1", "escalated")
                said = ended(w, "PODS-1")["not_run"]
                assert all(branch in said for branch in branches), said
                assert "more than one pod" in said and "fresh: true" in said, said
                assert tries.read_text().splitlines() == ["none"]
                assert results_branches(w.bare) == branches
                await restarted(w, service, "PODS-1", fresh=True)
                await until(w, service, "PODS-1", "escalated")
                assert tries.read_text().splitlines() == ["none", "none"]
            finally:
                await service.kill()

    asyncio.run(scenario())


@requires_postgres
@pytest.mark.parametrize("why", [{"clone_ended": True}, {"earlier_unread": "unread"}])
@pytest.mark.parametrize("lost", [False, True], ids=["reported", "lost"])
def test_a_pod_that_never_started_its_command_does_not_speak_for_one_that_did(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, why: dict[str, Any], lost: bool
) -> None:
    """The failed pod is listed first or last alike, and its own report is in the item's history."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)

            def add(name: str) -> None:
                second_pod(w, name, {"outcome": "failed", "reason": "x", **why}, None, code=1)
                pods = [key for key in w.cluster.objects if key[0] == "pod"]
                for key in pods[:-1]:  # the one that ran is listed after it
                    w.cluster.objects[key] = w.cluster.objects.pop(key)

            beside(w, monkeypatch, add)
            if lost:
                w.lost.add("SIDE-1")
            script = "mkdir -p out; echo x > out/kept; exit 3"
            service = Service(w)
            try:
                assert (await admit(w, "SIDE-1", command(argv=["sh", "-c", script]))).status == 201
                await until(w, service, "SIDE-1", "escalated")
            finally:
                await service.kill()
            detail = ended(w, "SIDE-1")
            assert "not_run" not in detail, detail
            if not lost:
                assert detail["exit_code"] == 3
                assert on_branch(w, detail["results_branch"]) == {"out/kept": "x"}
            assert sorted(kept["outcome"] for kept in reports(w, "SIDE-1")) == (
                ["cloned", "failed"] if lost else ["command-failed", "failed"]
            )

    asyncio.run(scenario())
