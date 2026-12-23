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
  in the command's container.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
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
            admitted = w.admit("RUN-1", lane="lab", spec=spec)
            assert admitted.status == 201, admitted.body
            assert w.admit("PLAIN-1").status == 201
            w.held.add("RUN-1")
            service = Service(w)
            try:
                await until(w, service, "RUN-1", "running")
                await drive(w, service, lambda: bool(jobs(w)), "its Job")
                pods += jobs(w)
                # The commit the ref named is recorded; the branch moving on changes nothing.
                recorded = w.api.ws("GET", "/items/RUN-1", "viewer").body["spec"]["command"]
                assert recorded["commit"] == commit and recorded["ref"] == "experiment"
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
            assert detail["results_branch"] == "results/RUN-1"
            assert isinstance(detail["seconds"], int)
            # The branch: the commit, and the folder alone on top of it.
            head = remote_head(w.bare, "results/RUN-1")
            assert head == detail["results_commit"]
            assert git("rev-parse", f"{head}^", cwd=w.bare).strip() == commit
            changed = git("diff", "--name-only", commit, str(head), cwd=w.bare).split()
            assert changed == ["out/given.json", "out/runs/loss.log"]
            files = on_branch(w, "results/RUN-1")
            assert files["out/runs/loss.log"] == "0.5\n0.25"  # ignored by git, kept
            # What was left out is named, on the item and on the branch.
            message = git("log", "-1", "--format=%B", str(head), cwd=w.bare)
            assert detail["left_out_count"] == 3
            for name in ("out/weights.bin (size", "out/config.txt (it holds", "out/passwd (not"):
                assert any(said.startswith(name) for said in detail["left_out"]), detail
                assert name in message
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
    assert job["spec"]["activeDeadlineSeconds"] > 360 * 60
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
            for item, spec in asked.items():
                assert w.admit(item, lane="lab", spec=spec).status == 201
            w.command_seconds = 3
            service = Service(w)
            try:
                for item, outcome, code in (
                    ("FAIL-1", "command-failed", 3),
                    ("SLOW-1", "command-limit", 143),
                ):
                    await until(w, service, item, "escalated")
                    detail = ended(w, item)
                    assert outcome in [e["facts"].get("outcome") for e in w.timeline(item)]
                    assert detail["exit_code"] == code and detail["commit"] == commit
                    assert detail["results_branch"] == f"results/{item}"
                    assert "out/runs/loss.log" in on_branch(w, f"results/{item}")
                    question = w.api.ws("GET", f"/items/{item}", "viewer").body["question"]
                    assert question["answers"] == ["restart", "withdraw", "wait"], question
                    assert w.path(item).count("running") == 1  # no retry by itself
                refused = answer(w, "FAIL-1", "continue")
                assert refused.status == 422, refused.body
                first = remote_head(w.bare, "results/FAIL-1")
                assert answer(w, "FAIL-1", "restart").status in (200, 201, 202)
                await drive(w, service, lambda: w.path("FAIL-1").count("running") == 2, "again")
                await until(w, service, "FAIL-1", "escalated")
                again = ended(w, "FAIL-1")["results_branch"]
                assert again != "results/FAIL-1" and again.startswith("results/FAIL-1@")
                assert remote_head(w.bare, "results/FAIL-1") == first  # never replaced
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
            assert w.states() == {}
            for limit in (1, 1440):
                assert (
                    w.admit(f"OK-{limit}", lane="lab", spec=command("0", limit=limit)).status == 201
                )

    asyncio.run(scenario())


@requires_postgres
def test_a_ref_that_names_nothing_is_not_run(tmp_path: pathlib.Path) -> None:
    """A ref that names no branch or commit of the repository makes no Job: a person is asked, and
    told why. Once the branch is there a restart runs it. A full commit id is a ref too."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            commit = experiment(w)
            assert w.admit("LOST-1", lane="lab", spec=command("0", ref="nowhere")).status == 201
            assert w.admit("ID-1", lane="lab", spec=command("0", ref=commit)).status == 201
            service = Service(w)
            try:
                await until(w, service, "ID-1", "delivered")
                await until(w, service, "LOST-1", "escalated")
                question = w.api.ws("GET", "/items/LOST-1", "viewer").body["question"]
                assert question["answers"] == ["restart", "withdraw", "wait"], question
                assert "'nowhere' names no branch" in ended(w, "LOST-1")["not_run"]
                assert [b["item"] for b in w.ran] == ["ID-1"]
                w.fake.push(w.repo, "nowhere", sha=commit)
                assert answer(w, "LOST-1", "restart").status in (200, 201, 202)
                await until(w, service, "LOST-1", "delivered")
            finally:
                await service.kill()
            assert ended(w, "ID-1")["commit"] == commit
            assert ended(w, "LOST-1")["commit"] == commit

    asyncio.run(scenario())


# --- the worker's steps, with no kernel ----------------------------------------------------------


AGENTS = {mode: ["agent"] for mode in ("build", "fix", "review")}


def job_of(argv: list[str], secrets: tuple[str, ...] = (), minutes: int = 1) -> dict[str, Any]:
    from sortyard.kernel.capabilities import load
    from sortyard.lane.worker import WorkerConfig, command_manifest

    asked = {"argv": argv, "limit": minutes, "secrets": list(secrets)}
    return command_manifest("job-1", load(LAB), WorkerConfig(agents=AGENTS), asked)


def brief_of(bare: pathlib.Path, commit: str) -> dict[str, Any]:
    return {
        "version": 1,
        "mode": "command",
        "item": "RUN-9",
        "dispatch": 4,
        "clone_url": bare.as_uri(),
        "commit": commit,
        "results": "out",
        "results_branch": "results/RUN-9",
    }


def seeded(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    from tests.worker_harness import make_remote

    bare = make_remote(tmp_path)
    return bare, str(remote_head(bare, "main"))


def ran(tmp_path: pathlib.Path, script: str, **more: Any) -> tuple[dict[str, Any], pathlib.Path]:
    bare, commit = seeded(tmp_path)
    job = job_of(["sh", "-c", script], ("WAREHOUSE_KEY",))
    status, text = run_command_job(
        tmp_path / "job", brief_of(bare, commit), job, lambda name, key: KEY_VALUE, **more
    )
    assert status == 0, text
    result: dict[str, Any] = json.loads(text)
    return result, bare


@pytest.mark.parametrize("script", ["mkdir out", "true"])
def test_a_command_that_leaves_no_results_makes_no_branch(
    tmp_path: pathlib.Path, script: str
) -> None:
    result, bare = ran(tmp_path, script)
    assert result["outcome"] == "completed" and "results_branch" not in result
    assert git("branch", "--list", "results/*", cwd=bare) == ""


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


def test_a_container_killed_whole_still_has_its_results_pushed(tmp_path: pathlib.Path) -> None:
    """Out of memory, the kernel kills the entry point with the command: nothing is sealed."""
    lines: list[str] = []
    script = "mkdir out; echo part > out/part.txt; kill -9 $PPID; sleep 1"
    result, bare = ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    assert (result["outcome"], result["exit_code"]) == ("command-failed", 137)
    assert git("show", "results/RUN-9:out/part.txt", cwd=bare) == "part"
    assert any("container was killed" in line for line in lines)


def test_results_that_cannot_be_pushed_are_never_a_delivery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, commit = seeded(tmp_path)
    for name in ("results/RUN-9", "results/RUN-9@4"):
        git("branch", name, "main", cwd=bare)
    job = job_of(["sh", "-c", "mkdir out; echo x > out/x"])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(quick(tmp_path)), *path()]))
    _, text = run_command_job(tmp_path / "job", brief_of(bare, commit), job, lambda n, k: "")
    result = json.loads(text)
    assert result["outcome"] == "command-failed" and result["exit_code"] == 0
    assert "not pushed" in result["reason"]
    assert remote_head(bare, "results/RUN-9") == commit  # what was there is still there


def path() -> list[str]:
    return [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]


def quick(tmp_path: pathlib.Path) -> pathlib.Path:
    """A directory whose `sitecustomize` makes the push's pauses short."""
    made = tmp_path / "quick"
    made.mkdir()
    (made / "sitecustomize.py").write_text(
        "from sortyard.services import command_run\ncommand_run.RETRY = (0.1,)\n"
    )
    return made


def test_a_named_secret_read_from_a_model_credential_makes_no_job() -> None:
    """R1: whatever the variable is called, a command gets no credential the agents run on."""
    from sortyard.kernel.capabilities import load
    from sortyard.lane.worker import WorkerConfig, command_manifest

    lane = load(LAB)
    asked = {"argv": ["true"], "limit": 1}
    config = WorkerConfig(agents=AGENTS, secrets={"OTHER_KEY": ("models", "ANTHROPIC_API_KEY")})
    with pytest.raises(LookupError, match="OTHER_KEY"):
        command_manifest("job-1", lane, config, {**asked, "secrets": ["OTHER_KEY"]})
    with pytest.raises(LookupError, match="NOBODYS_KEY"):
        command_manifest("job-1", lane, config, {**asked, "secrets": ["NOBODYS_KEY"]})
