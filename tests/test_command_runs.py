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
    # No other container reads the named secrets: push checks the values the command was given.
    others = [e for n, c in containers.items() if n != "agent" for e in c["env"]]
    assert not [e for e in others if "valueFrom" in e]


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
                    assert detail["results_branch"] == f"results/{item}"
                    assert "out/runs/loss.log" in on_branch(w, f"results/{item}")
                    question = w.api.ws("GET", f"/items/{item}", "viewer").body["question"]
                    assert question["answers"] == ["restart", "withdraw", "wait"], question
                    assert w.path(item).count("running") == 1  # no retry by itself
                    if item == "SLOW-1":  # the minute asked for, the Job's start to its end
                        assert 30 < detail["seconds"] <= 60, detail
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
    has failed, and its push's report is the item's all the same."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            shell = "mkdir out; echo part > out/part.txt; kill -{} $PPID; sleep 60"
            w.overdue.add("LATE-1")
            service = Service(w)
            try:
                for item, number in (("KILLED-1", "KILL"), ("LATE-1", "TERM")):
                    spec = command("0", argv=["sh", "-c", shell.format(number)])
                    assert (await admit(w, item, spec)).status == 201
                for item, outcome, code in (
                    ("KILLED-1", "command-failed", 137),
                    ("LATE-1", "command-limit", 143),
                ):
                    await until(w, service, item, "escalated")
                    detail, branch = ended(w, item), f"results/{item}"
                    assert (detail["exit_code"], detail["results_branch"]) == (code, branch)
                    assert "out/part.txt" in on_branch(w, branch)
                    question = w.api.ws("GET", f"/items/{item}", "viewer").body["question"]
                    assert question["answers"] == ["restart", "withdraw", "wait"], question
                    (kept,) = reports(w, item)
                    assert (kept["outcome"], kept["results_branch"]) == (outcome, branch)
            finally:
                await service.kill()

    asyncio.run(scenario())


@requires_postgres
@pytest.mark.parametrize("seen", ["running", "bound", "begun"])
def test_a_command_withdrawn_while_it_runs_still_has_its_results_saved(
    tmp_path: pathlib.Path, seen: str
) -> None:
    """Its push keeps a live token until it has ended; the results branch is then on the item's
    history, and the token is revoked. So too when its pod is on a node and its status names no
    container yet, or only says that the pod runs."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            w.held.add("GONE-1")
            service = Service(w)
            try:
                assert (await admit(w, "GONE-1", command("0"))).status == 201
                await drive(w, service, lambda: bool(jobs(w)), "its Job")
                (job,) = jobs(w)
                name = job["metadata"]["name"]
                await drive(w, service, lambda: not w.cluster.unstartable(name), "its Secret")
                if seen == "running":
                    w.cluster.finish(name, "", running=["agent", "push"])  # its pod runs
                else:
                    pod = w.cluster._pod_of(name)
                    pod["spec"]["nodeName"] = "node-1"
                    pod["status"] = {"phase": "Pending" if seen == "bound" else "Running"}
                first = w.cluster.secret_value(name, "token")
                assert answer(w, "GONE-1", "withdraw").status in (200, 201, 202)
                await until(w, service, "GONE-1", "withdrawn")
                # An hour on, its token would be dead: another is put in its place.
                secret = w.cluster.objects[("secret", name)]
                for key in secret["metadata"]["annotations"]:
                    secret["metadata"]["annotations"][key] = "1"

                def replaced() -> bool:
                    return bool(w.cluster.secret_value(name, "token") != first)

                for _ in range(40):
                    await service.collect_pass()
                    if replaced():
                        break
                    await asyncio.sleep(0.25)
                assert replaced()
                w.held.clear()
                await drive(w, service, lambda: not jobs(w), "its Job collected and gone")
            finally:
                await service.kill()
            assert "out/runs/loss.log" in on_branch(w, "results/GONE-1")
            (kept,) = reports(w, "GONE-1")
            assert kept["results_branch"] == "results/GONE-1" and kept["exit_code"] == 0
            assert name not in w.cluster.names("secret")
            assert w.states()["GONE-1"] == "withdrawn"

    asyncio.run(scenario())


@requires_postgres
def test_a_command_withdrawn_before_its_pod_has_a_node_never_runs(tmp_path: pathlib.Path) -> None:
    """Nothing of it can have started: its token goes at once, and its Job with it."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            w.held.add("EARLY-1")
            service = Service(w)
            try:
                assert (await admit(w, "EARLY-1", command("0"))).status == 201
                await drive(w, service, lambda: bool(jobs(w)), "its Job")
                name = jobs(w)[0]["metadata"]["name"]
                await drive(w, service, lambda: not w.cluster.unstartable(name), "its Secret")
                assert answer(w, "EARLY-1", "withdraw").status in (200, 201, 202)
                await until(w, service, "EARLY-1", "withdrawn")
                await drive(w, service, lambda: not jobs(w), "its Job gone")
            finally:
                await service.kill()
            assert name not in w.cluster.names("secret")
            assert git("branch", "--list", "results*", cwd=w.bare) == ""

    asyncio.run(scenario())


@requires_postgres
def test_a_command_whose_results_could_have_no_branch_is_not_run(tmp_path: pathlib.Path) -> None:
    """The repository takes no new branch: known before the command starts, and a person's."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            refuse_pushes(w.bare)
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

    asyncio.run(scenario())


def refuse_pushes(bare: pathlib.Path) -> pathlib.Path:
    hook = bare / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    return hook


# --- the worker's steps, with no kernel ----------------------------------------------------------


AGENTS = {mode: ["agent"] for mode in ("build", "fix", "review")}


def job_of(argv: list[str], secrets: tuple[str, ...] = (), minutes: int = 1) -> dict[str, Any]:
    from sortyard.kernel.capabilities import load
    from sortyard.lane.worker import WorkerConfig, command_manifest

    asked = {"argv": argv, "limit": minutes, "secrets": list(secrets)}
    config = WorkerConfig(agents=AGENTS, own_secrets=frozenset())
    return command_manifest("job-1", load(LAB), config, asked, clean=lambda secret, key: True)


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


def test_a_log_that_is_no_text_keeps_its_last_part(tmp_path: pathlib.Path) -> None:
    """Bytes that are no UTF-8 take three each in the kept log: they are counted as kept."""
    from sortyard.kernel.store import LOG_CAP

    lines: list[str] = []
    script = "yes $(printf '\\377\\376\\375\\000') | head -c 9000000; echo; echo the last line"
    ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    assert "the last line\n" in lines
    assert sum(len(line.encode()) for line in lines) < LOG_CAP * 3 // 4


@pytest.mark.parametrize("line", ["", "x"])
def test_a_log_of_short_lines_is_read_to_its_end(tmp_path: pathlib.Path, line: str) -> None:
    """Kubernetes puts a time of 31 bytes before each line, and one read of the log is capped:
    what is printed fits in it with those, in a container that ends and in one that is killed."""
    from sortyard.lane.joblog import READ_CAP

    for name, end in (("ends", ""), ("killed", "; sleep 0.5; kill -9 $PPID; sleep 1")):
        read: dict[str, int] = {}
        lines: list[str] = []

        def forward(
            step: str, line: str, read: dict[str, int] = read, lines: list[str] = lines
        ) -> None:
            read[step] = read.get(step, 0) + 31 + len(line.encode())
            lines.append(line)

        root = tmp_path / name
        root.mkdir()
        ran(root, f"yes '{line}' | head -c 3000000; echo the last line{end}", forward=forward)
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


def test_no_secret_value_is_printed_or_kept_on_disk(tmp_path: pathlib.Path) -> None:
    """Whatever its shape: in one write or two, encoded, at the start of the log or in its end."""
    lines: list[str] = []
    script = (
        'echo "one $WAREHOUSE_KEY"; echo "$WAREHOUSE_KEY" >&2;'
        " printf 'two warehouse-'; sleep 0.3; echo key-4f2a;"
        ' printf %s "user:$WAREHOUSE_KEY" | base64;'
        ' seq 1 300000; echo "three $WAREHOUSE_KEY end"; printf warehouse-key-4f2'
    )
    result, _ = ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    said = "".join(lines)
    assert result["exit_code"] == 0
    assert "one ***\n" in said and "two ***\n" in said and "three *** end\n" in said
    assert "warehouse-key" not in said and "FyZWhvdXNlLWtleS" not in said
    disk = [p for p in (tmp_path / "job" / "work").rglob("*") if p.is_file()]
    assert disk and not [p for p in disk if KEY_VALUE.encode() in p.read_bytes()]


def test_the_results_are_checked_for_the_very_values_the_command_had(
    tmp_path: pathlib.Path,
) -> None:
    """A short value too, and the one the container started with, whatever the Secret holds now."""
    bare, commit = seeded(tmp_path)
    script = 'mkdir out; echo "v=$WAREHOUSE_KEY." > out/leak; echo fine > out/fine'
    given = iter(["q7", "rotated-since"])
    job = job_of(["sh", "-c", script], ("WAREHOUSE_KEY",))
    _, text = run_command_job(
        tmp_path / "job", brief_of(bare, commit), job, lambda name, key: next(given)
    )
    result = json.loads(text)
    assert result["left_out"] == ["out/leak (it holds a credential)"]
    assert git("ls-tree", "-r", "--name-only", "results/RUN-9", "out/", cwd=bare) == "out/fine"


@pytest.mark.parametrize("act", ["rm", 'echo \'{"values": "[]", "digest": "0"}\' >'])
def test_results_that_cannot_be_checked_are_not_pushed(tmp_path: pathlib.Path, act: str) -> None:
    script = f'mkdir out; echo x > out/x; {act} "{tmp_path}/job/seal/command-values"'
    result, bare = ran(tmp_path, script)
    assert result["outcome"] == "command-failed" and "could not be checked" in result["reason"]
    assert git("branch", "--list", "results*", cwd=bare) == ""


def test_every_file_left_out_for_its_size_is_named(tmp_path: pathlib.Path) -> None:
    script = (
        "mkdir out; python3 -c 'for n in range(5100):"
        ' open(f"out/big-{n:04}.bin", "wb").truncate(50_000_001)\''
    )
    lines: list[str] = []
    result, bare = ran(tmp_path, script, forward=lambda step, line: lines.append(line))
    assert result["left_out_count"] == 5100 and len(result["left_out"]) == 5
    message = git("log", "-1", "--format=%B", "results/RUN-9", cwd=bare)
    assert all(f"- out/big-{n:04}.bin (size" in message for n in range(5100))
    assert sum(len(line) for line in lines) < 100_000  # the log stays short


def test_a_pod_told_to_end_stops_its_command_and_pushes_its_results(
    tmp_path: pathlib.Path,
) -> None:
    script = "mkdir out; echo part > out/part.txt; kill -TERM $PPID; sleep 60"
    result, bare = ran(tmp_path, script)
    assert (result["outcome"], result["exit_code"]) == ("command-failed", 143)
    assert result["stopped"] is True
    assert git("show", "results/RUN-9:out/part.txt", cwd=bare) == "part"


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
    hook = refuse_pushes(bare)  # while the command runs, the remote stops taking a push
    ready = hook.rename(hook.with_name("later"))
    job = job_of(["sh", "-c", f'mkdir out; echo x > out/x; mv "{ready}" "{hook}"'])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(quick(tmp_path)), *path()]))
    _, text = run_command_job(tmp_path / "job", brief_of(bare, commit), job, lambda n, k: "")
    result = json.loads(text)
    assert result["outcome"] == "command-failed" and result["exit_code"] == 0
    assert "not pushed" in result["reason"]
    assert remote_head(bare, "results/RUN-9") == commit  # nor could the empty branch go


def test_results_have_a_branch_from_before_the_command_starts(tmp_path: pathlib.Path) -> None:
    """The branch is there, at the commit, while the command runs, so nothing made meanwhile can
    take its place: neither a branch below it nor one that would be above it."""
    bare, commit = seeded(tmp_path)
    script = (
        f'cd "{bare}"; git rev-parse results/RUN-9 > "{tmp_path}/there";'
        " git branch results main; git branch results/RUN-9/child main;"
        ' cd "$OLDPWD"; mkdir out; echo x > out/x'
    )
    job = job_of(["sh", "-c", script])
    _, text = run_command_job(tmp_path / "job", brief_of(bare, commit), job, lambda n, k: "")
    result = json.loads(text)
    assert (tmp_path / "there").read_text().strip() == commit
    assert (result["outcome"], result["results_branch"]) == ("completed", "results/RUN-9")
    listed = git("branch", "--list", "results*", "--format=%(refname:short)", cwd=bare)
    assert listed.split() == ["results/RUN-9"]


def test_a_results_branch_someone_moved_is_not_replaced(tmp_path: pathlib.Path) -> None:
    bare, commit = seeded(tmp_path)
    script = (
        f'mkdir out; echo x > out/x; cd "{bare}"; git update-ref refs/heads/results/RUN-9'
        " $(git -c user.name=x -c user.email=x@x commit-tree -p main -m theirs main^{tree})"
    )
    job = job_of(["sh", "-c", script])
    _, text = run_command_job(tmp_path / "job", brief_of(bare, commit), job, lambda n, k: "")
    result = json.loads(text)
    assert (result["outcome"], result["results_branch"]) == ("completed", "results/RUN-9@4")
    assert git("log", "-1", "--format=%s", "results/RUN-9", cwd=bare).strip() == "theirs"


@pytest.mark.parametrize(
    "there", [["results/RUN-9", "results/RUN-9@4"], ["results/RUN-9/child"], ["results"]]
)
def test_results_have_a_branch_whatever_branches_are_there(
    tmp_path: pathlib.Path, there: list[str]
) -> None:
    """Git holds no branch below another: whichever of the two is there first, and even a branch
    `results`, the results are saved, and nothing there is replaced."""
    bare, commit = seeded(tmp_path)
    for name in there:
        git("branch", name, "main", cwd=bare)
    job = job_of(["sh", "-c", "mkdir out; echo x > out/x"])
    for item in ("RUN-9", "RUN-9/child/x"):
        brief = {**brief_of(bare, commit), "item": item, "results_branch": f"results/{item}"}
        root = tmp_path / item.replace("/", "-")
        _, text = run_command_job(root, brief, job, lambda n, k: "")
        result = json.loads(text)
        assert result["outcome"] == "completed", result
        assert git("show", f"{result['results_branch']}:out/x", cwd=bare) == "x"
        assert result["results_branch"] not in there
    for name in there:
        assert remote_head(bare, name) == commit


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
