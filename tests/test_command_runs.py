"""Acceptance (sy-command-runs): an item that is a command to run, not a change to make.

Through the API and the kernel service, on the runtime harness (tests/runtime_harness.py): a
project follows `command-stage`, a person posts an item naming a script, and the item's one Job
runs it through the worker's real entry point against a git remote on disk.

- CASE 1. A command that exits 0 is delivered; its item names the exit code, commit and results
  branch, and that branch holds the results folder.
- CASE 2. A command that fails or reaches its limit still has its results pushed, and stops at a
  decision with restart, withdraw and wait.
- CASE 3. A secret the lane does not declare, a limit outside 1 to 1440, or a project without
  command-stage is refused at admission.
- CASE 4. The Job's pod has the named lane secrets and no model credential and no repository token
  in the command's container; no container writes a secret's value to a file.
- CASE 5. When the results branch cannot be created or updated, the command never starts.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pathlib
import re
import shutil
import textwrap
import time
from collections.abc import Mapping
from typing import Any

import pytest

from tests.pg import requires_postgres
from tests.runtime_harness import LANE, Service, World, drive, world
from tests.worker_harness import git, remote_head, run_command_job

KEY_VALUE = "warehouse-key-4f2a"
LAB = (
    LANE.replace('lane = "walwarden"', 'lane = "lab"')
    + """
[[secrets]]
name = "WAREHOUSE_KEY"

[[secrets]]
name = "OTHER_KEY"

[[secrets]]
name = "PYTHONPATH"

[[secrets]]
name = "GIT_EXEC_PATH"
"""
)
#: The script the items name: what it was given goes to its results, with a file git ignores, a
#: file that holds its key, a link and a file over the 50 MB in all.
SCRIPT = """
import json, os, pathlib, sys, time

out = pathlib.Path("out")
out.mkdir(exist_ok=True)
(out / "given.json").write_text(json.dumps({
    "argv": sys.argv[1:],
    "names": sorted(os.environ),
    "files": sorted(p.name for p in pathlib.Path(".").iterdir()),
    "key": os.environ.get("WAREHOUSE_KEY") is not None,
}))
(out / "runs").mkdir(exist_ok=True)
(out / "runs" / "loss.log").write_text("0.5\\n0.25\\n")
print("the script ran", flush=True)
if "extras" in sys.argv:
    (out / "config.txt").write_text("key: " + os.environ["WAREHOUSE_KEY"])
    (out / "passwd").symlink_to("/etc/passwd")
    with (out / "weights.bin").open("wb") as weights:
        weights.truncate(50_000_001)
if "none" in sys.argv:
    __import__("shutil").rmtree(out)
if "hang" in sys.argv:
    time.sleep(600)
sys.exit(int(sys.argv[1]))
"""


def follow(w: World) -> None:
    body = {"follow": "command-stage", "reason": "commands run here"}
    made = w.api.ws("POST", "/definitions/state-table/versions", "operator", body)
    assert made.status == 201, made.body


def command(*args: str, **more: Any) -> dict[str, Any]:
    argv = ["python3", "experiment.py", *args]
    asked = {"argv": argv, "ref": "experiment", "limit": 360, "secrets": ["WAREHOUSE_KEY"]}
    outcome = "the experiment's numbers are on a branch"
    return {"workflow": "command", "outcome": outcome, "command": {**asked, **more}}


def experiment(w: World) -> str:
    """The branch the items run at, on the remote and in the GitHub fake; its commit."""
    seed = w.root / "seed"
    git("checkout", "--quiet", "-b", "experiment", cwd=seed)
    (seed / "experiment.py").write_text(SCRIPT)
    (seed / ".gitignore").write_text("*.log\n")
    git("add", "experiment.py", ".gitignore", cwd=seed)
    git("commit", "--quiet", "-m", "the experiment", cwd=seed)
    git("push", "--quiet", w.bare.as_uri(), "experiment", cwd=seed)
    commit = git("rev-parse", "HEAD", cwd=seed).strip()
    w.fake.push(w.repo, "experiment", sha=commit)
    w.cluster.add_secret("warehouse-key", {"WAREHOUSE_KEY": KEY_VALUE})
    return commit


async def admit(w: World, item: str, spec: Mapping[str, Any]) -> Any:
    """A person's admission of a command item, while the kernel service runs beside the API."""
    return await asyncio.to_thread(w.admit, item, lane="lab", spec=dict(spec))


def move(w: World) -> str:
    """The branch the items run at moves on, to a script that fails; its new commit."""
    seed = w.root / "seed"
    (seed / "experiment.py").write_text("raise SystemExit(9)\n")
    git("commit", "--quiet", "-am", "moved", cwd=seed)
    git("push", "--quiet", w.bare.as_uri(), "experiment", cwd=seed)
    commit = git("rev-parse", "HEAD", cwd=seed).strip()
    w.fake.push(w.repo, "experiment", sha=commit)
    return commit


def results_branches(bare: pathlib.Path) -> list[str]:
    said = git("branch", "--list", "sortyard-*", "--format=%(refname:short)", cwd=bare)
    return sorted(said.split())


def named_for(item: str, branch: str) -> bool:
    """Whether `branch` is one a try of `item` made for its results."""
    return re.fullmatch(f"sortyard-results-{item}-[0-9a-f]{{8}}", branch) is not None


def assert_opened(bare: pathlib.Path, at: str, commit: str) -> None:
    """`at` is the one empty commit a results branch gets on `commit` before its command starts."""
    assert git("log", "-1", "--format=%P %s", at, cwd=bare).strip() == f"{commit} Run started"
    body = git("log", "-1", "--format=%b", at, cwd=bare)  # this try's alone
    assert re.search(r"^Try: sortyard-results-\S+, dispatch \d+\nNonce: [0-9a-f]{32}$", body), body
    assert git("diff", "--name-only", commit, at, cwd=bare).strip() == ""


def on_branch(w: World, branch: str) -> dict[str, str]:
    """Every file of the results folder on a branch of the remote, with its text."""
    listed = git("ls-tree", "-r", "--name-only", branch, "out/", cwd=w.bare).splitlines()
    return {name: git("show", f"{branch}:{name}", cwd=w.bare) for name in listed}


def ended(w: World, item: str) -> dict[str, Any]:
    """What the item says of its last run, as a person reads it: where the item is delivered, or
    in the question it waits on."""
    detail: dict[str, Any] = w.api.ws("GET", f"/items/{item}", "viewer").body["detail"]
    return dict(detail["question"]["detail"] if "question" in detail else detail)


async def until(w: World, service: Service, item: str, state: str) -> None:
    await drive(w, service, lambda: w.states().get(item) == state, state)


@requires_postgres
def test_a_command_that_exits_0_is_delivered_with_its_results_on_a_branch(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1 and CASE 4, and beside them an ordinary item, which is built as before."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            commit = experiment(w)
            pods: list[dict[str, Any]] = []
            spec = command("0", "a $(b) c", "extras")
            w.held.add("RUN-1")
            service = Service(w)
            try:
                admitted = await admit(w, "RUN-1", spec)
                assert admitted.status == 201, admitted.body
                # The commit is the item's the moment it is admitted: the branch moves on right
                # then, to a script that fails, and changes nothing.
                recorded = w.api.ws("GET", "/items/RUN-1", "viewer").body["spec"]["command"]
                assert recorded["commit"] == commit and recorded["ref"] == "experiment"
                moved = move(w)
                assert moved != commit
                assert w.admit("PLAIN-1").status == 201
                await until(w, service, "RUN-1", "running")
                await drive(w, service, lambda: bool(jobs(w)), "its Job")
                pods += jobs(w)
                w.held.clear()
                await until(w, service, "RUN-1", "delivered")
                await until(w, service, "PLAIN-1", "merged")
            finally:
                await service.kill()
            path = w.path("RUN-1")
            assert not {"building", "checking", "reviewing", "decision"} & set(path), path
            assert path[-2:] == ["running", "delivered"]
            detail = ended(w, "RUN-1")
            assert detail["exit_code"] == 0 and detail["commit"] == commit
            branch = detail["results_branch"]
            assert named_for("RUN-1", branch) and results_branches(w.bare) == [branch]
            assert isinstance(detail["seconds"], int)
            # The branch: the commit, the empty one that opened it, and the folder alone on top.
            head = remote_head(w.bare, branch)
            assert head == detail["results_commit"]
            assert git("rev-parse", f"{head}~2", cwd=w.bare).strip() == commit
            assert_opened(w.bare, f"{head}^", commit)
            changed = git("diff", "--name-only", commit, str(head), cwd=w.bare).split()
            assert changed == ["out/given.json", "out/runs/loss.log"]
            files = on_branch(w, branch)
            assert files["out/runs/loss.log"] == "0.5\n0.25"  # ignored by git, kept
            # What was left out is counted on the item, by why, and named on the branch alone.
            message = git("log", "-1", "--format=%B", str(head), cwd=w.bare)
            assert detail["left_out_count"] == 3
            assert sorted(detail["left_out"]) == [
                "1 (credential)",
                "1 (not a regular file)",
                "1 (size)",
            ]
            for line in (
                '- "out/weights.bin" (size: 50000001 bytes, over the 50 MB in all)',
                '- "out/config.txt" (credential)',
                '- "out/passwd" (not a regular file)',
            ):
                assert line in message.splitlines(), message
            said = json.dumps(w.api.ws("GET", "/items/RUN-1", "viewer").body)
            assert not [n for n in ("weights.bin", "config.txt", "passwd") if n in said]
            # CASE 4, as the command saw it: its argv as written, its key, and no credential.
            given = json.loads(files["out/given.json"])
            assert given["argv"] == ["0", "a $(b) c", "extras"] and given["key"] is True
            assert "experiment.py" in given["files"]
            ours = [n for n in given["names"] if n.startswith("SORTYARD_")]
            assert ours == ["SORTYARD_DEADLINE"] and "MODEL_API_KEY" not in given["names"]
            # No review and no pull request of it; the ordinary item had both.
            assert [b["mode"] for b in w.ran if b["item"] == "RUN-1"] == ["command"]
            assert [b["mode"] for b in w.ran if b["item"] == "PLAIN-1"] == ["build", "review"]
            assert not [p for p in w.repo.pulls if "RUN-1" in p.branch]
            the_pod_is_confined(pods)

    asyncio.run(scenario())


def jobs(w: World) -> list[dict[str, Any]]:
    """The Jobs of command items in the cluster."""
    found = (w.cluster.get("job", name) for name in w.cluster.names("job"))
    return [j for j in found if j["metadata"]["labels"].get("sortyard.dev/stage") == "command"]


def the_pod_is_confined(found: list[dict[str, Any]]) -> None:
    """CASE 4: the named secret in the command's container, and nothing else of the kind."""
    (job,) = found
    pod = job["spec"]["template"]["spec"]
    assert job["spec"]["activeDeadlineSeconds"] == 360 * 60  # the spec's limit, no more
    assert pod["terminationGracePeriodSeconds"] == 900  # what the push has beyond it
    assert job["spec"]["backoffLimit"] == 0
    containers = {c["name"]: c for c in [*pod["initContainers"], *pod["containers"]]}
    assert set(containers) == {"clone", "agent", "push"}
    ran = containers["agent"]
    assert ran["command"][-1] == "command"
    drawn = {e["name"]: e["valueFrom"] for e in ran["env"] if "valueFrom" in e}
    assert drawn == {
        "WAREHOUSE_KEY": {"secretKeyRef": {"name": "warehouse-key", "key": "WAREHOUSE_KEY"}}
    }
    assert "envFrom" not in ran
    plain = {e["name"] for e in ran["env"] if "valueFrom" not in e}
    assert plain == {"SORTYARD_COMMAND", "SORTYARD_WORKDIR", "SORTYARD_SEAL_DIR"}
    mounted = {m["name"] for m in ran["volumeMounts"]}
    assert not {"github", "state", "verify", "brief", "credential"} & mounted, mounted
    assert ran["securityContext"]["readOnlyRootFilesystem"] is True
    assert "MODEL" not in json.dumps(pod).upper()
    # Push, which keeps them out of the results, reads the same ones by the same references,
    # under names of ours.
    push = containers["push"]["env"]
    read = {e["name"]: e["valueFrom"] for e in push if "valueFrom" in e}
    assert read == {"SORTYARD_CHECK_SECRET_0": drawn["WAREHOUSE_KEY"]}
    assert not [e for e in containers["clone"]["env"] if "valueFrom" in e]
    (sealed,) = [m for m in containers["push"]["volumeMounts"] if m["name"] == "seal"]
    assert sealed["readOnly"] is True


@requires_postgres
def test_a_command_that_fails_or_reaches_its_limit_keeps_its_results_and_asks_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2: a failed command, then the same one at its limit after a restart, whose results
    go beside the first ones; then a person withdraws it."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            commit = experiment(w)
            asked = {"FAIL-1": command("3"), "SLOW-1": command("0", "hang", limit=1)}
            service = Service(w)
            try:
                for item, spec in asked.items():
                    assert (await admit(w, item, spec)).status == 201
                for item, outcome, code in (
                    ("FAIL-1", "command-failed", 3),
                    ("SLOW-1", "command-limit", 143),
                ):
                    await until(w, service, item, "escalated")
                    detail = ended(w, item)
                    assert outcome in [e["facts"].get("outcome") for e in w.timeline(item)]
                    assert detail["exit_code"] == code and detail["commit"] == commit
                    assert named_for(item, detail["results_branch"])
                    assert "out/runs/loss.log" in on_branch(w, detail["results_branch"])
                    question = w.api.ws("GET", f"/items/{item}", "viewer").body["question"]
                    assert question["answers"] == ["restart", "withdraw", "wait"], question
                    assert w.path(item).count("running") == 1  # no retry by itself
                    if item == "SLOW-1":  # the minute asked for, the Job's start to its end
                        assert 30 < detail["seconds"] <= 60, detail
                refused = answer(w, "FAIL-1", "continue")
                assert refused.status == 422, refused.body
                before = ended(w, "FAIL-1")["results_branch"]
                first = remote_head(w.bare, before)
                assert answer(w, "FAIL-1", "restart").status in (200, 201, 202)
                await drive(w, service, lambda: w.path("FAIL-1").count("running") == 2, "again")
                await until(w, service, "FAIL-1", "escalated")
                again = ended(w, "FAIL-1")["results_branch"]
                assert again != before and named_for("FAIL-1", again)
                assert remote_head(w.bare, before) == first  # never replaced
                assert remote_head(w.bare, again) not in (None, first)
                assert answer(w, "FAIL-1", "withdraw").status in (200, 201, 202)
                await until(w, service, "FAIL-1", "withdrawn")
            finally:
                await service.kill()

    asyncio.run(scenario())


def answer(w: World, item: str, given: str) -> Any:
    body = {"answer": given, "reason": "the lead looked at it"}
    return w.api.ws("POST", f"/items/{item}/requests", "admin", body)


@requires_postgres
def test_a_command_admission_cannot_run_is_refused(tmp_path: pathlib.Path) -> None:
    """CASE 3, with the other ways a command spec is not one; no item exists after any."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            before = w.admit("RUN-0", lane="lab", spec=command("0"))
            assert before.status == 422 and "no-command-stage" in json.dumps(before.body)
            follow(w)
            bare = command("0")
            del bare["command"]["limit"]
            refused: list[tuple[Mapping[str, Any], str]] = [
                (command("0", secrets=["WAREHOUSE_KEY", "NOBODYS_KEY"]), "undeclared-secret"),
                (command("0", secrets=["MODEL_API_KEY"]), "model-credential"),
                *((command("0", limit=n), "bad-limit") for n in (0, 1441, -5, 1.5, "60", True)),
                (bare, "bad-limit"),
                (command("0", argv="python3 experiment.py"), "bad-command"),
                (command("0", argv=[]), "bad-command"),
                (command("0", results="../elsewhere"), "bad-command"),
                (command("0", results="/etc"), "bad-command"),
                (command("0", results=".git"), "bad-command"),
                (command("0", shell=True), "bad-command"),
            ]
            for n, (spec, why) in enumerate(refused):
                got = w.admit(f"BAD-{n}", lane="lab", spec=spec)
                assert got.status == 422 and why in json.dumps(got.body), (spec, got.body)
            # With no kernel to read the ref, nothing is admitted; a ref that names nothing is
            # refused, and one that does is admitted at either end of the limit.
            assert w.states() == {}
            experiment(w)
            service = Service(w)
            try:
                lost = await admit(w, "LOST-1", command("0", ref="nowhere"))
                assert lost.status == 422 and "unknown-ref" in json.dumps(lost.body), lost.body
                assert w.states() == {}
                for limit in (1, 1440):
                    made = await admit(w, f"OK-{limit}", command("0", limit=limit))
                    assert made.status == 201, made.body
                again = await admit(w, "OK-1", command("0", limit=1))
                assert again.status == 200, again.body  # the same request again
            finally:
                await service.kill()

    asyncio.run(scenario())


@requires_postgres
def test_a_command_marked_an_ask_is_judged_as_a_command(tmp_path: pathlib.Path) -> None:
    """CASE 3 on a project whose table takes asks: the runner `ask` is no way round it."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            body = {"follow": "spec-stage", "reason": "asks are written here"}
            made = w.api.ws("POST", "/definitions/state-table/versions", "operator", body)
            assert made.status == 201, made.body
            wrong = {"secrets": ["NOBODYS_KEY"], "limit": 0}
            got = w.admit("ASK-1", lane="lab", spec={**command("0", **wrong), "runner": "ask"})
            said = json.dumps(got.body)
            assert got.status == 422, got.body
            for why in ("no-command-stage", "undeclared-secret", "bad-limit", "no ask"):
                assert why in said, said
            assert w.states() == {}

    asyncio.run(scenario())


@requires_postgres
def test_a_full_commit_id_is_a_ref(tmp_path: pathlib.Path) -> None:
    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            commit = experiment(w)
            service = Service(w)
            try:
                assert (await admit(w, "ID-1", command("0", ref=commit))).status == 201
                await until(w, service, "ID-1", "delivered")
            finally:
                await service.kill()
            assert ended(w, "ID-1")["commit"] == commit

    asyncio.run(scenario())


def reports(w: World, item: str) -> list[dict[str, Any]]:
    """What the item's history keeps of its Jobs' own reports."""
    return [e["facts"] for e in w.timeline(item) if e["transition"]["name"] == "report"]


@requires_postgres
def test_a_failed_job_whose_push_reported_keeps_its_results(tmp_path: pathlib.Path) -> None:
    """The command's container killed whole, and one ended by the Job's own deadline: each Job
    has failed, and its push's report is the item's all the same. A command that would exit 0
    when told to stop has reached its limit too, and so has one that exits 0 by itself once
    the pod is told to end: neither is a delivery."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            shell = "mkdir out; echo part > out/part.txt; kill -{} $PPID; sleep 60"
            tidy = "trap 'exit 0' TERM; mkdir out; echo part > out/part.txt; kill -TERM $PPID;"
            tidy += " while :; do sleep 0.1; done"
            quick = "mkdir out; echo part > out/part.txt; kill -TERM $PPID; exit 0"
            w.overdue |= {"LATE-1", "TIDY-1", "QUICK-1"}
            service = Service(w)
            try:
                for item, script in (
                    ("KILLED-1", shell.format("KILL")),
                    ("LATE-1", shell.format("TERM")),
                    ("TIDY-1", tidy),
                    ("QUICK-1", quick),
                ):
                    spec = command("0", argv=["sh", "-c", script])
                    assert (await admit(w, item, spec)).status == 201
                for item, outcome, code in (
                    ("KILLED-1", "command-failed", 137),
                    ("LATE-1", "command-limit", 137),
                    ("TIDY-1", "command-limit", 137),
                    ("QUICK-1", "command-limit", None),  # 0, or 137 when it was killed first
                ):
                    await until(w, service, item, "escalated")
                    detail = ended(w, item)
                    branch = detail["results_branch"]
                    assert detail["exit_code"] in ((0, 137) if code is None else (code,))
                    assert named_for(item, branch)
                    assert "out/part.txt" in on_branch(w, branch)
                    question = w.api.ws("GET", f"/items/{item}", "viewer").body["question"]
                    assert question["answers"] == ["restart", "withdraw", "wait"], question
                    (kept,) = reports(w, item)
                    assert (kept["outcome"], kept["results_branch"]) == (outcome, branch)
            finally:
                await service.kill()

    asyncio.run(scenario())


@requires_postgres
@pytest.mark.parametrize("running", [False, True])
def test_a_withdrawn_command_loses_its_token_at_once(tmp_path: pathlib.Path, running: bool) -> None:
    """Its results are not wanted: whatever its pod does, nothing keeps its repository token."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            w.held.add("GONE-1")
            service = Service(w)
            try:
                assert (await admit(w, "GONE-1", command("0"))).status == 201
                await drive(w, service, lambda: bool(jobs(w)), "its Job")
                name = jobs(w)[0]["metadata"]["name"]
                await drive(w, service, lambda: not w.cluster.unstartable(name), "its Secret")
                if running:
                    w.cluster.finish(name, "", running=["agent", "push"])
                assert answer(w, "GONE-1", "withdraw").status in (200, 201, 202)
                await until(w, service, "GONE-1", "withdrawn")
                gone = lambda: name not in w.cluster.names("secret")  # noqa: E731
                await drive(w, service, gone, "its token gone")
                if running:
                    w.cluster.finish(name, "", 1)
                await drive(w, service, lambda: not jobs(w), "its Job gone")
            finally:
                await service.kill()
            assert results_branches(w.bare) == []

    asyncio.run(scenario())


@requires_postgres
@pytest.mark.parametrize("refused", ["create", "update"])
def test_a_command_whose_results_branch_cannot_be_written_is_not_run(
    tmp_path: pathlib.Path, refused: str
) -> None:
    """CASE 5: the repository takes no new branch, or no push to one that is there: known before
    the command starts, and a person's."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            refuse_pushes(w.bare, refused)
            marker = tmp_path / "it-ran"
            service = Service(w)
            try:
                spec = command("0", argv=["touch", str(marker)])
                assert (await admit(w, "NOWHERE-1", spec)).status == 201
                await until(w, service, "NOWHERE-1", "escalated")
                question = w.api.ws("GET", "/items/NOWHERE-1", "viewer").body["question"]
                assert question["answers"] == ["restart", "withdraw", "wait"], question
            finally:
                await service.kill()
            assert not marker.exists()
            assert len(results_branches(w.bare)) == (refused == "update")

    asyncio.run(scenario())


def refuse_pushes(bare: pathlib.Path, refused: str) -> None:
    """The remote refuses every push that creates a branch, or every one that updates one."""
    hook = bare / "hooks" / "update"
    hook.parent.mkdir(exist_ok=True)
    test = "=" if refused == "create" else "!="
    hook.write_text(f'#!/bin/sh\n[ -z "$(echo "$2" | tr -d 0)" ] && new=1\n! [ "$new" {test} 1 ]\n')
    hook.chmod(0o755)


# --- the worker's steps, with no kernel ----------------------------------------------------------


AGENTS = {mode: ["agent"] for mode in ("build", "fix", "review")}


def job_of(
    argv: list[str], secrets: tuple[str, ...] = (), minutes: int = 1, earlier: bool = False
) -> dict[str, Any]:
    from sortyard.kernel.capabilities import load
    from sortyard.lane.worker import WorkerConfig, command_manifest

    asked = {"argv": argv, "limit": minutes, "secrets": list(secrets)}
    config = WorkerConfig(agents=AGENTS, own_secrets=frozenset())
    lane = load(LAB)
    return command_manifest("job-1", lane, config, asked, None, lambda secret, key: True, earlier)


def brief_of(bare: pathlib.Path, commit: str) -> dict[str, Any]:
    return {
        "version": 1,
        "mode": "command",
        "item": "RUN-9",
        "dispatch": 4,
        "clone_url": bare.as_uri(),
        "commit": commit,
        "results": "out",
    }


def seeded(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    from tests.worker_harness import make_remote

    bare = make_remote(tmp_path)
    return bare, str(remote_head(bare, "main"))


def ran(
    tmp_path: pathlib.Path, script: str, value: str = KEY_VALUE, **more: Any
) -> tuple[dict[str, Any], pathlib.Path]:
    bare, commit = seeded(tmp_path)
    job = job_of(["sh", "-c", script], ("WAREHOUSE_KEY",))
    status, text = run_command_job(
        tmp_path / "job", brief_of(bare, commit), job, lambda name, key: value, **more
    )
    assert status == 0, text
    result: dict[str, Any] = json.loads(text)
    return result, bare


@pytest.mark.parametrize("script", ["mkdir out", "true"])
def test_a_command_that_leaves_no_results_leaves_its_branch_as_it_was_opened(
    tmp_path: pathlib.Path, script: str
) -> None:
    result, bare = ran(tmp_path, script)
    assert result["outcome"] == "completed" and "results_branch" not in result
    (branch,) = results_branches(bare)  # never deleted
    assert_opened(bare, branch, str(remote_head(bare, "main")))


def test_a_program_that_is_not_there_is_a_failed_command(tmp_path: pathlib.Path) -> None:
    bare, commit = seeded(tmp_path)
    brief, job = brief_of(bare, commit), job_of(["no-such-program"])
    status, text = run_command_job(tmp_path / "job", brief, job, lambda name, key: "")
    result = json.loads(text)
    assert (status, result["outcome"], result["exit_code"]) == (0, "command-failed", 127)


def test_a_long_log_keeps_its_start_and_its_last_part(tmp_path: pathlib.Path) -> None:
    """What the containers print fits the kept log, so its last lines are in it."""
    from sortyard.kernel.store import LOG_CAP

    lines: list[str] = []
    script = "echo first; seq 1 700000; echo the last line; exit 5"
    result, _ = ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    kept = [line.rstrip("\n") for line in lines]
    assert result["exit_code"] == 5
    assert sum(len(line.encode()) + 1 for line in kept) < LOG_CAP
    assert "first" in kept and "the last line" in kept and "700000" in kept
    assert "350000" not in kept  # the middle is what is left out
    assert any("log shortened" in line for line in kept)


def test_a_log_that_is_no_text_keeps_its_last_part(tmp_path: pathlib.Path) -> None:
    """Bytes that are no UTF-8 take three each in the kept log: they are counted as kept."""
    from sortyard.kernel.store import LOG_CAP

    lines: list[str] = []
    script = "yes $(printf '\\377\\376\\375\\000') | head -c 9000000; echo; echo the last line"
    ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    assert "the last line\n" in lines
    assert sum(len(line.encode()) for line in lines) < LOG_CAP * 3 // 4


#: Run by a command before it kills its container: wait until the entry point has read and kept
#: the output's last line (a container killed before that loses it), or fail after 30 seconds.
#: A piece counts once its line has ended: one read as it is being written is cut anywhere.
WAIT_KEPT = """
import base64, pathlib, re, sys, time

until = time.monotonic() + 30
while time.monotonic() < until:
    pieces = {}
    for file in pathlib.Path(sys.argv[1]).glob("command-log-*"):
        for found in re.finditer(rb"(?m)^([0-9]+) [0-9a-f]{64} (\\S+)\\n", file.read_bytes()):
            pieces[int(found[1])] = base64.b64decode(found[2])
    if b"".join(pieces[n] for n in sorted(pieces)).endswith(b"the last line\\n"):
        sys.exit(0)
    time.sleep(0.05)
sys.exit("the output's end was not read in 30 seconds")
"""


def test_a_log_read_slowly_keeps_its_end(tmp_path: pathlib.Path) -> None:
    """Acceptance (sy-short-lines-test-waits-for-end, CASE 1): whatever reads the container's log
    stalls for longer than the entry point waits for anything it ends (20 seconds), and the
    command ends meanwhile with its last lines unread."""
    lines: list[str] = []

    def forward(step: str, line: str) -> None:
        if line == "1\n":
            time.sleep(25)
        lines.append(line)

    result, _ = ran(tmp_path, "seq 1 30000; echo the last line", forward=forward)
    assert result["exit_code"] == 0
    assert [line for line in lines if line[0].isdigit()] == [f"{n}\n" for n in range(1, 30001)]
    ended = next(n for n, line in enumerate(lines) if "the command ended" in line)
    assert lines[ended - 1] == "the last line\n"


@pytest.mark.parametrize("line", ["", "x"])
def test_a_log_of_short_lines_is_read_to_its_end(tmp_path: pathlib.Path, line: str) -> None:
    """Kubernetes puts a time of 31 bytes before each line, and one read of the log is capped:
    what is printed fits in it with those, in a container that ends and in one that is killed."""
    from sortyard.lane.joblog import READ_CAP

    waits = tmp_path / "wait.py"
    waits.write_text(WAIT_KEPT)
    kept = tmp_path / "killed" / "job" / "seal"
    kill = f'; python3 "{waits}" "{kept}" || exit 9; kill -9 $PPID; sleep 1'
    for name, end, code in (("ends", "", 0), ("killed", kill, 137)):
        read: dict[str, int] = {}
        lines: list[str] = []

        def forward(
            step: str, line: str, read: dict[str, int] = read, lines: list[str] = lines
        ) -> None:
            read[step] = read.get(step, 0) + 31 + len(line.encode())
            lines.append(line)

        root = tmp_path / name
        root.mkdir()
        script = f"yes '{line}' | head -c 3000000; echo the last line{end}"
        result, _ = ran(root, script, forward=forward)
        assert result["exit_code"] == code, "9: the output's end was not read in 30 seconds"
        assert "the last line\n" in lines
        assert max(read.values()) < READ_CAP // 4, read


@pytest.mark.parametrize("end", ["exit 0", "kill -9 $PPID; sleep 1"])
def test_the_commands_own_writes_to_the_kept_end_are_never_printed(
    tmp_path: pathlib.Path, end: str
) -> None:
    """R10: the command can write where its output's end is kept for a container killed whole.
    Whatever it puts there, its key or lines shaped as the entry point's, nothing prints it."""
    kept = tmp_path / "job" / "seal"
    code = (
        "import base64, os, sys\n"
        "key = os.environ['WAREHOUSE_KEY'].encode()\n"
        "said = base64.b64encode(b'\\nforged ' + key + b'\\n')\n"
        "for name in ('command-log-0', 'command-log-1'):\n"
        "    with open(os.path.join(sys.argv[1], name), 'ab') as file:\n"
        "        file.write(b'\\nforged ' + key + b'\\n')\n"
        "        file.write(b'\\n999999 ' + b'0' * 64 + b' ' + said + b'\\n')\n"
    )
    (tmp_path / "forge.py").write_text(code)
    script = (
        "seq 1 300000; echo the last line; sleep 0.5;"
        f' python3 "{tmp_path}/forge.py" "{kept}"; {end}'
    )
    lines: list[str] = []
    ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    said = "".join(lines)
    assert KEY_VALUE not in said and "forged" not in said
    assert "the last line\n" in lines and "300000\n" in lines


def holding(root: pathlib.Path) -> list[pathlib.Path]:
    """The files below `root` that hold the key, as it is or in base64."""
    key = KEY_VALUE.encode()
    files = [p for p in root.rglob("*") if p.is_file()]
    assert files
    return [p for p in files if any(k in p.read_bytes() for k in (key, base64.b64encode(key)))]


def test_no_secret_value_is_printed_or_kept_on_disk(tmp_path: pathlib.Path) -> None:
    """Whatever its shape: in one write or two, encoded, at the start of the log or in its end."""
    lines: list[str] = []
    held: list[pathlib.Path] = []

    def forward(step: str, line: str) -> None:
        lines.append(line)
        if line.startswith("one "):  # while the command runs
            held.extend(holding(tmp_path / "job"))

    script = (
        'echo "one $WAREHOUSE_KEY"; echo "$WAREHOUSE_KEY" >&2;'
        " printf 'two warehouse-'; sleep 0.3; echo key-4f2a;"
        ' printf %s "user:$WAREHOUSE_KEY" | base64;'
        ' seq 1 300000; echo "three $WAREHOUSE_KEY end"; printf warehouse-key-4f2'
    )
    result, _ = ran(tmp_path, script, forward=forward)
    said = "".join(lines)
    assert result["exit_code"] == 0
    assert "one ***\n" in said and "two ***\n" in said and "three *** end\n" in said
    assert "warehouse-key" not in said and "FyZWhvdXNlLWtleS" not in said
    assert not held and not holding(tmp_path / "job")


def test_a_short_secret_is_kept_out_of_the_log_and_the_results(tmp_path: pathlib.Path) -> None:
    """A value of four bytes, as it is and in full base64."""
    lines: list[str] = []
    script = (
        'mkdir out; echo "v=$WAREHOUSE_KEY." > out/plain; echo fine > out/fine;'
        ' printf %s "$WAREHOUSE_KEY" | base64 | tee out/encoded'
    )
    result, bare = ran(tmp_path, script, "q7x9", forward=lambda step, line: lines.append(line))
    assert "***\n" in lines and "cTd4OQ" not in "".join(lines)
    assert result["left_out"] == ["2 (credential)"]
    branch = result["results_branch"]
    assert git("ls-tree", "-r", "--name-only", branch, "out/", cwd=bare) == "out/fine"


def test_push_starts_git_without_the_secrets(tmp_path: pathlib.Path) -> None:
    """Git hands its environment to the remote's hook here: the results' push has no secret."""
    seen, hook = tmp_path / "seen", tmp_path / "walwarden" / "app.git" / "hooks" / "update"
    script = (
        f'mkdir -p "{hook.parent}"; echo "#!/bin/sh" > "{hook}";'
        f' echo \'env > "{seen}"\' >> "{hook}"; chmod +x "{hook}";'
        " mkdir out; echo x > out/x"
    )
    result, _ = ran(tmp_path, script)
    assert result["results_branch"]
    given = seen.read_text()
    assert "PATH=" in given and "SORTYARD_CHECK_SECRET" not in given and KEY_VALUE not in given


def test_a_secrets_name_means_nothing_to_the_containers_of_ours(tmp_path: pathlib.Path) -> None:
    """R10: a lane may call a secret PYTHONPATH, which Python loads code by, or GIT_EXEC_PATH,
    which git finds its programs by. Only the command's container has them under those names;
    push starts with neither, and still keeps both values out of the results."""
    theirs, started = tmp_path / "theirs", tmp_path / "started"
    theirs.mkdir()
    (theirs / "sitecustomize.py").write_text(
        f"import sys\nopen({str(started)!r}, 'a').write(sys.orig_argv[-1] + '\\n')\n"
    )
    values = {"PYTHONPATH": str(theirs), "GIT_EXEC_PATH": "/nowhere/git-programs"}
    script = (
        'mkdir out; echo "$PYTHONPATH" > out/one; echo "$GIT_EXEC_PATH" > out/two; echo x > out/x'
    )
    job = job_of(["sh", "-c", script], ("PYTHONPATH", "GIT_EXEC_PATH"))
    pod = job["spec"]["template"]["spec"]
    drawn = {
        c["name"]: [(e["name"], e["valueFrom"]) for e in c["env"] if "valueFrom" in e]
        for c in (*pod["initContainers"], *pod["containers"])
    }
    sources = [source for _, source in drawn["agent"]]
    assert [name for name, _ in drawn["agent"]] == list(values)
    ours = ["SORTYARD_CHECK_SECRET_0", "SORTYARD_CHECK_SECRET_1"]
    assert drawn == {
        "clone": [],
        "agent": drawn["agent"],
        "push": list(zip(ours, sources, strict=True)),
    }
    for container in (*pod["initContainers"], *pod["containers"]):
        assert container["name"] == "agent" or not {e["name"] for e in container["env"]} & {*values}

    bare, commit = seeded(tmp_path)
    status, text = run_command_job(
        tmp_path / "job", brief_of(bare, commit), job, lambda name, key: values[key]
    )
    result = json.loads(text)
    assert (status, result["outcome"]) == (0, "completed"), text
    assert started.read_text().split() == ["command"]  # it is loaded where it is given, alone
    assert result["left_out"] == ["2 (credential)"]
    branch = result["results_branch"]
    assert git("ls-tree", "-r", "--name-only", branch, "out/", cwd=bare) == "out/x"


def test_results_that_cannot_be_checked_for_a_secret_are_not_kept(tmp_path: pathlib.Path) -> None:
    """Push is given one secret fewer than the spec names: it pushes nothing, and says so."""
    bare, commit = seeded(tmp_path)
    job = job_of(["sh", "-c", "mkdir out; echo x > out/x"], ("WAREHOUSE_KEY", "OTHER_KEY"))
    (push,) = [c for c in job["spec"]["template"]["spec"]["containers"] if c["name"] == "push"]
    push["env"] = [e for e in push["env"] if e["name"] != "SORTYARD_CHECK_SECRET_1"]
    _, text = run_command_job(tmp_path / "job", brief_of(bare, commit), job, lambda n, k: KEY_VALUE)
    result = json.loads(text)
    assert (result["outcome"], result["exit_code"]) == ("command-failed", 0), text
    assert result["reason"] == f"{NOT_KEPT}: a secret to check them for was not given"
    assert "results_branch" not in result
    (branch,) = results_branches(bare)
    assert_opened(bare, branch, commit)


NOT_KEPT = "the results were not kept"


def test_every_file_left_out_for_its_size_is_named(tmp_path: pathlib.Path) -> None:
    script = (
        "mkdir out; python3 -c 'for n in range(5100):"
        ' open(f"out/big-{n:04}.bin", "wb").truncate(50_000_001)\''
    )
    lines: list[str] = []
    result, bare = ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    assert result["left_out_count"] == 5100 and result["left_out"] == ["5100 (size)"]
    message = git("log", "-1", "--format=%B", result["results_branch"], cwd=bare)
    assert all(f'- "out/big-{n:04}.bin" (size' in message for n in range(5100))
    assert sum(len(line) for line in lines) < 100_000  # the log stays short


def test_files_left_out_for_their_size_have_names_of_their_own(tmp_path: pathlib.Path) -> None:
    """Names that are not UTF-8, not printable, or spelled as another's escape: each is told
    from the others, and gives back the file's very name."""
    names = [
        b"a\xff",
        b"a\xfe",
        b"a\x01",
        b"a\n",
        b"a?",
        b"a\\x01",
        b"a\xe2\x80\x8b",
        "aé".encode(),
    ]
    names.append("a\ufffd".encode())
    (tmp_path / "make.py").write_text(
        f"import os\nos.mkdir('out')\nfor name in {names!r}:\n"
        "    open(b'out/' + name, 'wb').truncate(50_000_001)\n"
    )
    result, bare = ran(tmp_path, f'python3 "{tmp_path}/make.py"')
    assert result["left_out_count"] == len(names)
    message = git("log", "-1", "--format=%B", result["results_branch"], cwd=bare)
    listed = re.findall(r'^- (".*") \(size: 50000001 bytes', message, re.MULTILINE)
    assert sorted(os.fsencode(json.loads(name)) for name in listed) == sorted(
        b"out/" + name for name in names
    )
    assert len(set(listed)) == len(names)


#: Each: a secret, and the name of a file that does not hold it, but that the commit's message
#: would spell it with: escaped, or with what is written around the name.
SPELLED = {
    "a control byte": (r"key\u0001value", b"key\x01value"),
    "a byte that is no UTF-8": (r"key\udcffvalue", b"key\xffvalue"),
    "a doubled backslash": (r"key\\\\value", rb"key\\value"),
    "a quote": (r"key\"value", b'key"value'),
    "the words after the name": ('keyvalue" (', b"keyvalue"),
    "the line before the name": ('Left out: 2\n- "out/a', b"a"),
    "a line and the next one's name": (')\n- "out/key', b"key"),
}


@pytest.mark.parametrize("large", [True, False], ids=["size", "link"])
@pytest.mark.parametrize("case", SPELLED)
def test_a_message_that_would_spell_a_secret_names_no_file(
    tmp_path: pathlib.Path, case: str, large: bool
) -> None:
    """The commit's message is checked whole. The log and the report name no file at all."""
    value, name = SPELLED[case]
    make = "open(p, 'wb').truncate(50_000_001)" if large else "os.symlink('/etc/passwd', p)"
    (tmp_path / "make.py").write_text(
        f"import os\nos.mkdir('out')\nfor name in {[name, b'fine']!r}:\n"
        f"    p = b'out/' + name\n    {make}\n"
    )
    lines: list[str] = []
    script = f'python3 "{tmp_path}/make.py"'
    result, bare = ran(tmp_path, script, value, forward=lambda step, line: lines.append(line))
    assert result["left_out"] == ["2 (size)" if large else "2 (not a regular file)"]
    message = git("log", "-1", "--format=%B", result["results_branch"], cwd=bare)
    assert value not in message and "out/" not in message
    # Each line of a secret is one too: a heading of ours that is one leaves no text at all.
    assert ("Left out: 2" in message) == ("Left out: 2" not in value) == bool(message)
    assert "out/" not in "".join(lines) + json.dumps(result)


@pytest.mark.parametrize("value", ["Left out: 1", "Results of", "The command ended"])
def test_a_message_whose_own_words_are_a_secret_is_empty(
    tmp_path: pathlib.Path, value: str
) -> None:
    """Without the files' names it would hold the secret yet: the results are kept with no text."""
    script = "mkdir out; echo x > out/x; ln -s /etc/passwd out/link"
    result, bare = ran(tmp_path, script, value)
    assert (result["outcome"], result["left_out"]) == ("completed", ["1 (not a regular file)"])
    branch = result["results_branch"]
    assert git("log", "-1", "--format=%B", branch, cwd=bare) == ""
    assert git("show", f"{branch}:out/x", cwd=bare) == "x"


def test_a_name_that_holds_a_secret_is_not_given(tmp_path: pathlib.Path) -> None:
    lines: list[str] = []
    script = 'mkdir out; echo x > "out/$WAREHOUSE_KEY"; ln -s /etc/passwd out/link'
    result, bare = ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    message = git("log", "-1", "--format=%B", result["results_branch"], cwd=bare)
    assert "- a file whose name holds a credential (credential)" in message.splitlines()
    assert '- "out/link" (not a regular file)' in message.splitlines()
    assert KEY_VALUE not in message + "".join(lines) + json.dumps(result)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_an_error_that_names_a_file_is_reported_in_a_fixed_sentence(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 3: a folder that can be listed and not entered. The system's error names the file."""
    lines: list[str] = []
    script = 'mkdir -p out/shut; echo x > "out/shut/$WAREHOUSE_KEY"; chmod 444 out/shut'
    result, _ = ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    assert result["reason"] == f"{NOT_KEPT}: they could not be read and committed"
    said = json.dumps(result) + "".join(lines)
    assert KEY_VALUE not in said and "shut" not in said


def test_a_refused_push_is_reported_in_a_fixed_sentence(tmp_path: pathlib.Path) -> None:
    """CASE 3: the remote refuses both branches, with words that name a file and hold the key."""
    hook = tmp_path / "walwarden" / "app.git" / "hooks" / "update"
    script = (
        f'mkdir -p "{hook.parent}"; printf "#!/bin/sh\\necho out/x $WAREHOUSE_KEY >&2\\nexit 1\\n"'
        f' > "{hook}"; chmod +x "{hook}"; mkdir out; echo x > out/x'
    )
    lines: list[str] = []
    result, _ = ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    reason = f"{NOT_KEPT}: neither their branch nor the one beside it took the push"
    assert (result["outcome"], result["reason"]) == ("command-failed", reason)
    assert f"sortyard-worker: {reason}\n" in lines
    said = json.dumps(result) + "".join(lines)
    assert KEY_VALUE not in said and "out/x" not in said


def test_a_name_that_holds_a_secret_hides_no_reason_and_no_count(tmp_path: pathlib.Path) -> None:
    """The report and the log say why the push failed, and how many files were left out by why,
    whatever one file's name holds."""
    hook = tmp_path / "walwarden" / "app.git" / "hooks" / "update"
    script = (
        f'mkdir -p "{hook.parent}"; printf "#!/bin/sh\\nexit 1\\n" > "{hook}"; chmod +x "{hook}";'
        ' mkdir out; echo x > "out/$WAREHOUSE_KEY"; ln -s /etc/passwd out/link'
    )
    lines: list[str] = []
    result, _ = ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    reason = f"{NOT_KEPT}: neither their branch nor the one beside it took the push"
    assert result["reason"] == reason and f"sortyard-worker: {reason}\n" in lines
    assert result["left_out_count"] == 2
    assert sorted(result["left_out"]) == ["1 (credential)", "1 (not a regular file)"]
    assert KEY_VALUE not in json.dumps(result) + "".join(lines)


def patched(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, step: str, code: str) -> None:
    """Have the container's `step` run `code` as its Python starts."""
    made = tmp_path / "timed"
    made.mkdir()
    (made / "sitecustomize.py").write_text(
        "import os, pathlib, signal, subprocess, sys, time\n"
        f"go = pathlib.Path({str(tmp_path / 'go')!r})\n"
        "def ended(child):\n"
        "    go.touch()\n"
        "    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)\n"
        f"if sys.orig_argv[-1] == {step!r}:\n" + textwrap.indent(code, "    ")
    )
    known = [str(made), *filter(None, [os.environ.get("PYTHONPATH")])]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(known))


def past_deadline(result: dict[str, Any]) -> str:
    """The outcome the launcher records of push's `result` when the Job's deadline passed."""
    from sortyard.lane.jobs import FAILED, JobStatus
    from sortyard.lane.worker import command_report

    status = JobStatus(FAILED, reason="DeadlineExceeded")
    return str(json.loads(command_report(json.dumps(result), status))["outcome"])


#: Its results, then its end by itself, exit 0, once it is let go on.
WAITS = "mkdir out; echo x > out/x; while ! [ -e '{go}' ]; do sleep 0.01; done"


@pytest.mark.parametrize("when", ["as it starts", "as the worker waits"])
@pytest.mark.parametrize("order", ["end notice", "notice end"])
def test_a_command_keeps_its_end_only_when_it_came_before_the_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str, when: str
) -> None:
    """The worker finds the two together, whether it has done no more than start the command or
    is about to look at the clock and wait: which came first is told all the same."""
    what = {"end": "ended(child)", "notice": "os.kill(os.getpid(), signal.SIGTERM)"}
    first, second = (what[name] for name in order.split())
    code = (
        "start, real, done = subprocess.Popen.__init__, time.monotonic, []\n"
        "def both(child):\n"
        "    done.append(child)\n"
        "    two = {signal.SIGTERM, signal.SIGCHLD}\n"
        "    mask = signal.pthread_sigmask(signal.SIG_BLOCK, two)\n"
        f"    {first}\n"
        f"    {second}\n"
        "    signal.pthread_sigmask(signal.SIG_SETMASK, mask)\n"
        "def init(self, *args, **more):\n"
        "    start(self, *args, **more)\n"
        "    def look():\n"
        "        done or both(self)\n"
        "        return real()\n"
        f"    if {when == 'as it starts'}:\n"
        "        both(self)\n"
        "    time.monotonic = look\n"
        "subprocess.Popen.__init__ = init\n"
    )
    patched(tmp_path, monkeypatch, "command", code)
    result, bare = ran(tmp_path, WAITS.format(go=tmp_path / "go"))
    kept = order == "end notice"
    assert result["exit_code"] == 0
    assert result["outcome"] == ("completed" if kept else "command-failed")
    assert past_deadline(result) == ("completed" if kept else "command-limit")
    assert git("show", f"{result['results_branch']}:out/x", cwd=bare) == "x"


def test_a_command_that_ended_as_its_limit_came_keeps_its_end(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker finds the limit past, and the command, which nothing stopped, ended."""
    code = (
        "real, start, past = time.monotonic, subprocess.Popen.__init__, []\n"
        "def init(self, *args, **more):\n"
        "    start(self, *args, **more)\n"
        "    def late():\n"
        "        if not past:\n"
        "            past.append(ended(self))\n"
        "        return real() + 55  # of 60: the grace after SIGTERM is not over\n"
        "    time.monotonic = late\n"
        "subprocess.Popen.__init__ = init\n"
    )
    # The first look at the clock once the command runs is the one that finds the limit past.
    patched(tmp_path, monkeypatch, "command", code)
    result, _ = ran(tmp_path, WAITS.format(go=tmp_path / "go"))
    assert (result["outcome"], result["exit_code"]) == ("completed", 0)


def test_a_container_killed_before_the_notice_was_not_stopped_by_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`push` is told to end once the command's container is gone, before it has seen that."""
    code = (
        "real = signal.signal\n"
        "def handle(number, handler):\n"
        "    real(number, handler)\n"
        "    if number == signal.SIGTERM:\n"
        "        os.kill(os.getpid(), signal.SIGTERM)\n"
        "signal.signal = handle\n"
    )
    patched(tmp_path, monkeypatch, "push", code)
    result, _ = ran(tmp_path, "mkdir out; echo x > out/x; kill -9 $PPID; sleep 1")
    assert (result["exit_code"], past_deadline(result)) == (137, "command-failed")


def test_a_command_that_exits_0_as_its_pod_is_told_to_end_has_not_completed(
    tmp_path: pathlib.Path,
) -> None:
    """It ends by itself after the notice, before the worker looks at it again."""
    script = "mkdir out; echo part > out/part.txt; kill -TERM $PPID; exit 0"
    result, bare = ran(tmp_path, script)
    assert (result["outcome"], result.get("stopped")) == ("command-failed", True)
    assert git("show", f"{result['results_branch']}:out/part.txt", cwd=bare) == "part"


def test_a_pod_told_to_end_stops_its_command_and_pushes_its_results(
    tmp_path: pathlib.Path,
) -> None:
    """At once: a command that takes its time to stop gets none past the notice."""
    script = (
        "trap 'sleep 1; echo late > out/late.txt; exit 0' TERM; mkdir out;"
        " echo part > out/part.txt; kill -TERM $PPID; while :; do sleep 0.1; done"
    )
    result, bare = ran(tmp_path, script)
    assert (result["outcome"], result["exit_code"]) == ("command-failed", 137)
    assert git("ls-tree", "-r", "--name-only", result["results_branch"], "out/", cwd=bare) == (
        "out/part.txt"
    )
    assert result["stopped"] is True
    assert git("show", f"{result['results_branch']}:out/part.txt", cwd=bare) == "part"


def test_a_container_killed_whole_still_has_its_results_pushed(tmp_path: pathlib.Path) -> None:
    """Out of memory, the kernel kills the entry point with the command: nothing is sealed."""
    lines: list[str] = []
    script = "mkdir out; echo part > out/part.txt; kill -9 $PPID; sleep 1"
    result, bare = ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    assert (result["outcome"], result["exit_code"]) == ("command-failed", 137)
    assert git("show", f"{result['results_branch']}:out/part.txt", cwd=bare) == "part"
    assert any("container was killed" in line for line in lines)


THEIRS = "$(git -c user.name=x -c user.email=x@x commit-tree -p main -m theirs main^{tree})"


@pytest.mark.parametrize("beside", [True, False])
def test_results_whose_branch_refuses_them_go_to_one_beside_it_or_to_a_person(
    tmp_path: pathlib.Path, beside: bool
) -> None:
    """While the command runs, someone moves its branch, and may take the one beside it too:
    nothing of theirs is replaced, and with both refused the item and the log say so."""
    bare, commit = seeded(tmp_path)
    script = (
        f'mkdir out; echo x > out/x; cd "{bare}"; mine=$(git branch --list "sortyard-*");'
        f" git update-ref refs/heads/$(echo $mine) {THEIRS}"
    )
    if not beside:
        script += "; git branch $(echo $mine)-r main"
    lines: list[str] = []
    job = job_of(["sh", "-c", script])
    _, text = run_command_job(
        tmp_path / "job",
        brief_of(bare, commit),
        job,
        lambda n, k: "",
        forward=lambda step, line: lines.append(line),
    )
    result, (mine, other) = json.loads(text), results_branches(bare)
    assert result["exit_code"] == 0 and other == f"{mine}-r"
    assert git("log", "-1", "--format=%s", mine, cwd=bare) == "theirs"
    if beside:
        assert (result["outcome"], result["results_branch"]) == ("completed", other)
        assert git("show", f"{other}:out/x", cwd=bare) == "x"
    else:
        assert result["outcome"] == "command-failed" and "results_branch" not in result
        why = f"{NOT_KEPT}: neither their branch nor the one beside it took the push"
        assert result["reason"] == why
        assert remote_head(bare, other) == commit
        assert f"sortyard-worker: {why}\n" in lines


@requires_postgres
def test_a_person_is_told_that_a_commands_results_were_not_kept(tmp_path: pathlib.Path) -> None:
    """Both branches refused, the command's exit 0 is no delivery: the question says why."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            hook = w.bare / "hooks" / "update"
            shut = f"mkdir out; echo x > out/x; printf '#!/bin/sh\nexit 1\n' > '{hook}'"
            spec = command("0", argv=["sh", "-c", f"{shut}; chmod +x '{hook}'"])
            hook.parent.mkdir(exist_ok=True)
            service = Service(w)
            try:
                assert (await admit(w, "LOST-1", spec)).status == 201
                await until(w, service, "LOST-1", "escalated")
            finally:
                await service.kill()
            detail = ended(w, "LOST-1")
            assert detail["exit_code"] == 0 and detail["results_branch"] is None
            assert "the results were not kept" in detail["not_pushed"]
            question = w.api.ws("GET", "/items/LOST-1", "viewer").body["question"]
            assert question["answers"] == ["restart", "withdraw", "wait"], question

    asyncio.run(scenario())


@pytest.mark.parametrize("same", [True, False])
def test_a_command_never_starts_on_a_branch_its_job_did_not_create(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, same: bool
) -> None:
    """The very name is taken, at the command's own commit too, which git calls up to date."""
    bare, commit = seeded(tmp_path)
    taken = "sortyard-results-RUN-9-0a0a0a0a"
    at = commit if same else git("commit-tree", "-m", "theirs", f"{commit}^{{tree}}", cwd=bare)
    git("branch", taken, at, cwd=bare)
    made = tmp_path / "known"
    made.mkdir()
    (made / "sitecustomize.py").write_text(
        "import secrets\nsecrets.token_hex = lambda size=32: '0a' * size\n"
    )
    known = [str(made), *filter(None, [os.environ.get("PYTHONPATH")])]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(known))
    job = job_of(["touch", str(tmp_path / "it-ran")])
    status, text = run_command_job(tmp_path / "job", brief_of(bare, commit), job, lambda n, k: "")
    assert status == 1 and json.loads(text)["outcome"] == "failed", text
    assert ("git did not create the branch" if same else "git push exited") in text
    assert not (tmp_path / "it-ran").exists()
    assert remote_head(bare, taken) == at and results_branches(bare) == [taken]


@pytest.mark.parametrize("which", ["create", "update"])
def test_a_command_never_starts_on_an_up_to_date_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """Another writer has the branch at the very commit clone pushes just before it does: git
    calls that up to date and exits 0, whatever the lease says."""
    bare, commit = seeded(tmp_path)
    real, tools = shutil.which("git"), tmp_path / "tools"
    tools.mkdir()
    lease = "--force-with-lease=*:" + ("" if which == "create" else "?*")
    (tools / "git").write_text(
        f"""#!/bin/sh
hit=; for each; do last=$each; case $each in {lease}) hit=1;; esac; done
[ "$1$hit" = push1 ] || exec "{real}" "$@"
"{real}" push --quiet "{bare}" "$last" || exit 1
"{real}" "$@"; code=$?
echo "$code" > "{tmp_path}/answered"
exit $code
"""
    )
    (tools / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    job = job_of(["touch", str(tmp_path / "it-ran")])
    status, text = run_command_job(tmp_path / "job", brief_of(bare, commit), job, lambda n, k: "")
    assert (tmp_path / "answered").read_text() == "0\n"
    assert status == 1 and f"git did not {which} the branch" in text, text
    assert not (tmp_path / "it-ran").exists()


def test_an_item_id_with_slashes_has_a_flat_branch(tmp_path: pathlib.Path) -> None:
    bare, commit = seeded(tmp_path)
    brief = {**brief_of(bare, commit), "item": "RUN-9/child:a..b"}
    job = job_of(["sh", "-c", "mkdir out; echo x > out/x"])
    _, text = run_command_job(tmp_path / "job", brief, job, lambda n, k: "")
    branch = json.loads(text)["results_branch"]
    assert re.fullmatch("sortyard-results-RUN-9-child-a--b-[0-9a-f]{8}", branch)
    assert git("show", f"{branch}:out/x", cwd=bare) == "x"


@pytest.mark.parametrize(
    "secrets",
    [
        {"OTHER_KEY": ("models", "value")},
        {"OTHER_KEY": ("shared", "ANTHROPIC_API_KEY")},
        {"OTHER_KEY": ("shared", "openai")},  # named for one, and mapped nowhere else
        {"OTHER_KEY": ("shared", "one"), "MODEL_API_KEY": ("shared", "one")},
        {"OTHER_KEY": ("shared", "one"), "CLAUDE_LOGIN": ("shared", "one")},
        {"OTHER_KEY": ("github-app", "private-key.pem")},
        {"OTHER_KEY": ("shared", "gh-token")},
        {"OTHER_KEY": ("shared", "two"), "GITHUB_TOKEN": ("shared", "two")},
        {"OTHER_KEY": ("a-job", "token")},  # a Secret Sortyard made: by its labels
        {"OTHER_KEY": ("a-login", "value")},
        {"OTHER_KEY": ("unreadable", "value")},
        {"OTHER_KEY": ("deploy-robot", "value")},  # a GitHub App's key, named for nothing
        {"OTHER_KEY": ("deploy-robot", "another")},
        {},  # read by its default name, `other-key`: one of Sortyard's own here
    ],
)
def test_a_secret_of_sortyards_own_makes_no_job(secrets: dict[str, tuple[str, str]]) -> None:
    """R1: whatever the variable is called, a command gets no credential the agents run on, and
    no repository token."""
    from sortyard.kernel.capabilities import load
    from sortyard.lane.worker import WorkerConfig, command_manifest, label_check

    def labels(secret: str) -> dict[str, str] | None:
        if secret == "unreadable":
            raise OSError
        ours = {"a-job": "sortyard.dev/job", "a-login": "sortyard.io/credential"}
        return {ours[secret]: "x"} if secret in ours else {}

    asked = {"argv": ["true"], "limit": 1, "secrets": ["OTHER_KEY"]}
    clean = label_check(labels)
    own = frozenset({"deploy-robot", "other-key"})
    given = {"OTHER_KEY": ("shared", "other")}
    plain = WorkerConfig(agents=AGENTS, secrets=given, own_secrets=own)
    assert command_manifest("job-1", load(LAB), plain, asked, clean=clean)
    with pytest.raises(LookupError, match="OTHER_KEY"):
        config = WorkerConfig(agents=AGENTS, secrets=secrets, own_secrets=own)
        command_manifest("job-1", load(LAB), config, asked, clean=clean)
    with pytest.raises(LookupError, match="NOBODYS_KEY"):
        command_manifest("job-1", load(LAB), plain, {**asked, "secrets": ["NOBODYS_KEY"]})
    # A deployment that does not say which Secrets are its own gives a command none.
    unsaid = WorkerConfig(agents=AGENTS, secrets=given)
    assert command_manifest("job-1", load(LAB), unsaid, {**asked, "secrets": []}, clean=clean)
    with pytest.raises(LookupError, match="own-secrets"):
        command_manifest("job-1", load(LAB), unsaid, asked, clean=clean)
