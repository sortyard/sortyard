"""Shared pieces of the worker tests: local git remotes, a scripted agent, and the lane.

Nothing here reaches a network. A remote is a bare repository on disk, cloned over `file://`.
The agent is a small Python script that writes down what it was given (its environment, its
standard input, its working directory, the clone's git configuration) and then does what its
first argument says, so a test can assert on what the real entry point handed it.
"""

from __future__ import annotations

import json
import os
import pathlib
import signal
import subprocess
import sys
from typing import Any

from sortyard.kernel.capabilities import Lane, load

TOKEN = "ghs_per0job1token2for3the4worker5tests"
DIGEST = "sha256:" + "c3" * 32
LANE: Lane = load(
    f"""
version = 1
lane = "walwarden"
resolver = "platform"
runner-pool = "walwarden-runners"

[images]
worker = "registry.test/walwarden/worker@{DIGEST}"
ci = "registry.test/walwarden/ci@{DIGEST}"

[[repositories]]
name = "walwarden/app"

[[repositories]]
name = "walwarden/infra"
workflow-files = true
proof = {{ tests = "./test.sh", system = "./smoke.sh", seconds = 600 }}

[[secrets]]
name = "DEPLOY_TOKEN"

[[secrets]]
name = "MODEL_API_KEY"

[[services]]
name = "cluster-api"
"""
)

AGENT = r"""
import json, os, pathlib, re, subprocess, sys

seen, action = pathlib.Path(sys.argv[1]), sys.argv[2]


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


seen.write_text(json.dumps({
    "env": dict(os.environ),
    "stdin": sys.stdin.read(),
    "cwd": os.getcwd(),
    "config": pathlib.Path(".git/config").read_text(),
    "remotes": git("remote", "-v"),
    "branch": git("rev-parse", "--abbrev-ref", "HEAD").strip(),
    "head": git("rev-parse", "HEAD").strip(),
    "files": sorted(p.name for p in pathlib.Path(".").iterdir() if p.name != ".git"),
}))


def commit(name):
    # The branch is in the content, so two items' commits are never the same commit.
    branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()
    path, text = pathlib.Path(name), "made by the agent on " + branch + "\n"
    if path.exists():  # a second fix of the same branch: a new commit all the same
        text = path.read_text() + "again on " + git("rev-parse", "HEAD")
    path.write_text(text)
    git("add", name)
    git("commit", "-q", "-m", "add " + name)


def brief():
    path = os.environ.get("SORTYARD_BRIEF")
    return json.loads(pathlib.Path(path).read_text()) if path else {}


def answer_the_brief():
    # What the one-pass workflow (SY-DEC-043) asks of a build and a fix, answered as a real
    # agent would on its last line: the local proof, and an answer per finding handed in.
    asked, said = brief(), {}
    if asked.get("proof"):
        said["proof"] = [
            {"what": "tests", "command": "pytest -q", "output": "3 passed"},
            {"what": "system", "command": "./run.sh", "output": "started; GET /healthz 200"},
        ]
    if asked.get("answers"):
        said["answers"] = {f["key"]: {"answer": "fixed"} for f in asked["answers"]}
    if said:
        print(json.dumps(said))


def condition(text):
    # The failure a finding names, without the head it was found at: a check that never
    # ran is reported against the current head, and every repair moves the head, so the
    # words differ each round while the failure is the same one.
    return re.sub(r"[0-9a-f]{40}([0-9a-f]{24})?", "<head>", str(text))


if action.startswith("commit-say:"):  # commit the file, then answer the rest
    _, name, said = action.split(":", 2)
    commit(name)
    print(said)
elif action.startswith("commit:"):
    commit(action.split(":", 1)[1])
    answer_the_brief()
elif action.startswith("plant:"):  # leave files the proof must not see, then commit one
    handoff = pathlib.Path(os.environ["SORTYARD_HANDOFF"])
    stash = handoff / "stash"
    stash.mkdir()
    (stash / "left.txt").write_text("left by the agent\n")
    stash.chmod(0)
    (handoff / "head.bundle").write_text("not a bundle")
    commit(action.split(":", 1)[1])
    answer_the_brief()
elif action.startswith("commit-dirty:"):  # commit one file, leave another uncommitted
    _, name, left = action.split(":", 2)
    commit(name)
    pathlib.Path(left).write_text("left uncommitted by the agent\n")
    answer_the_brief()
elif action.startswith("fix-or-stuck:"):
    # A fixer that ends the loop on evidence (SY-DEC-034): once a fix of its own was followed by
    # the finding it is given now, it answers stuck; until then it commits a repair.
    handed = brief()
    now = (handed.get("finding") or {}).get("finding")
    rounds = handed.get("history") or []
    if any(
        r.get("state") == "fixing" and condition(r.get("finding")) == condition(now)
        for r in rounds
    ):
        print(json.dumps({"outcome": "stuck", "reason": "the same finding came back after a fix"}))
    else:
        commit(action.split(":", 1)[1])
        answer_the_brief()
elif action == "hook":
    hook = pathlib.Path(".git/hooks/pre-push")
    hook.write_text("#!/bin/sh\nenv > " + str(seen) + ".hook\n")
    hook.chmod(0o755)
    commit("hooked.txt")
elif action == "review":
    # Approves once the fix is in, as a reviewer reading the branch would.
    print("I read the change.")
    handed = brief()
    if "recorded" in handed:  # a verify round: each recorded finding fixed once the fix is in
        fixed = {key: pathlib.Path("fix.txt").exists() for key in handed["recorded"]}
        print(json.dumps({"verdict": "verify", "fixed": fixed, "new": [],
                          "evidence": ["ls: fix.txt"]}))
    elif pathlib.Path("fix.txt").exists():
        print(json.dumps({"verdict": "approve", "checked": ["fix.txt is added"],
                          "evidence": ["ls: fix.txt"]}))
    else:
        print(json.dumps({"verdict": "findings", "findings": [
            {"key": "Missing fix.txt", "text": "The change does not add fix.txt."},
            {"key": "style", "text": "Second finding."}]}))
elif action.startswith("say:"):
    print(action.split(":", 1)[1])
elif action == "fail":
    sys.exit(3)
elif action.startswith("hang:"):
    # Runs on past any limit; told to stop (SIGTERM), it commits its work and ends. It starts
    # with SIGTERM blocked (run_worker's block_sigterm), so a stop sent before the handler is
    # in place waits for it instead of killing it.
    import signal

    def stop(*_):
        commit(action.split(":", 1)[1])
        sys.exit(124)  # stopped, its work committed: the one status a stopped run is pushed for

    signal.signal(signal.SIGTERM, stop)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    while True:
        signal.pause()
elif action.startswith("exit:"):
    # exit:<status>:<last line>: work committed, then the line, then that exit status.
    _, status, line = action.split(":", 2)
    commit("partial.txt")
    print("working")
    print(line)
    sys.exit(int(status))
"""


def git(*args: str, cwd: pathlib.Path) -> str:
    """git as the tests run it: no host configuration, a fixed identity."""
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "seed",
        "GIT_AUTHOR_EMAIL": "seed@example.invalid",
        "GIT_COMMITTER_NAME": "seed",
        "GIT_COMMITTER_EMAIL": "seed@example.invalid",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def make_remote(root: pathlib.Path, repository: str = "walwarden/app") -> pathlib.Path:
    """A bare repository at root/<repository>.git with one commit on main."""
    bare = root / f"{repository}.git"
    bare.mkdir(parents=True)
    git("init", "--quiet", "--bare", "--initial-branch=main", ".", cwd=bare)
    seed = root / "seed"
    seed.mkdir(exist_ok=True)
    git("init", "--quiet", "--initial-branch=main", ".", cwd=seed)
    (seed / "README.md").write_text("seed\n")
    git("add", "README.md", cwd=seed)
    git("commit", "--quiet", "-m", "seed", cwd=seed)
    git("push", "--quiet", bare.as_uri(), "main", cwd=seed)
    return bare


def remote_head(bare: pathlib.Path, branch: str) -> str | None:
    """The head of a branch on the remote, or nothing when the remote has no such branch."""
    done = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=bare,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.strip() or None


def agent_command(root: pathlib.Path, action: str, name: str = "seen") -> list[str]:
    """The argv of the scripted agent; what it saw lands in root/<name>.json."""
    script = root / "agent.py"
    script.write_text(AGENT)
    return [sys.executable, str(script), str(root / f"{name}.json"), action]


def seen(root: pathlib.Path, name: str = "seen") -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((root / f"{name}.json").read_text())
    return loaded


def run_worker(
    root: pathlib.Path,
    brief: dict[str, Any],
    token: str = TOKEN,
    *,
    token_in: str = "file",
    block_sigterm: bool = False,
) -> tuple[int, str]:
    """Run the real entry point as a Job's pod would: `clone`, then `agent`, then `push`, each
    its own process with its own environment, sharing the workspace directory. Only `clone`
    and `push` are given the state directory and the token file. Returns the exit status and
    the result text (the termination message) of `push`, or of `clone` when it failed, as a
    failed init container ends the pod.

    With `token_in="env"` the token is instead put in the environment of all three, the agent
    step included: the worst a deployment could do. With `block_sigterm` the agent step starts
    with SIGTERM blocked, as the agent command it runs does, until that unblocks it.
    """
    trusted, untrusted = worker_env(root, brief, token, token_in=token_in)
    status, text = 0, ""
    # A Job that proves (T1) has the `proof` container, which `push` waits for: run between.
    proving = bool(brief.get("proof")) and isinstance(brief.get("proof_run"), dict)
    if proving:
        for named in ("handoff", "proofkeys", "proofwork"):
            (root / named).mkdir(exist_ok=True)
        keys = {"SORTYARD_PROOF_KEYS": str(root / "proofkeys")}
        handoff = {"SORTYARD_HANDOFF": str(root / "handoff")}
        trusted, untrusted = {**trusted, **handoff, **keys}, {**untrusted, **handoff}
    for step in ("clone", "agent", "proof", "push") if proving else ("clone", "agent", "push"):
        if step == "proof":
            done = subprocess.run(
                [sys.executable, "-m", "sortyard.services.worker", "proof"],
                env=proof_env(root),
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            assert done.returncode == 0, "the proof container always exits 0"
            continue
        done = subprocess.run(
            [sys.executable, "-m", "sortyard.services.worker", step],
            env=untrusted if step == "agent" else trusted,
            preexec_fn=_block_sigterm if block_sigterm and step == "agent" else None,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert token not in done.stdout + done.stderr, f"{step} printed the token"
        status, text = done.returncode, (root / "result.json").read_text()
        if step == "agent":
            assert status == 0, "the agent container always exits 0"
        elif status != 0:
            break
    return status, text


def _block_sigterm() -> None:
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})


def proof_env(root: pathlib.Path) -> dict[str, str]:
    """The `proof` container's environment as the manifest gives it: the brief, the handoff,
    its keys and its own directory; no lane secret, no workspace, no token."""
    return {
        **{k: os.environ[k] for k in ("PATH", "LANG", "PYTHONPATH") if k in os.environ},
        "SORTYARD_BRIEF": str(root / "brief.json"),
        "SORTYARD_HANDOFF": str(root / "handoff"),
        "SORTYARD_PROOF_KEYS": str(root / "proofkeys"),
        "SORTYARD_PROOF_WORK": str(root / "proofwork"),
        "SORTYARD_RESULT": str(root / "proof-result.json"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }


def worker_env(
    root: pathlib.Path, brief: dict[str, Any], token: str = TOKEN, *, token_in: str = "file"
) -> tuple[dict[str, str], dict[str, str]]:
    """Lay out a Job's directories under `root` and give the environment of the containers
    that hold the token (`clone`, `push`) and of the one that does not (`agent`)."""
    root.mkdir(parents=True, exist_ok=True)
    for directory in ("work", "state"):
        (root / directory).mkdir(exist_ok=True)
    (root / "brief.json").write_text(json.dumps(brief))
    shared = {
        **{k: v for k, v in os.environ.items() if not k.startswith("SORTYARD_")},
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "SORTYARD_BRIEF": str(root / "brief.json"),
        "SORTYARD_WORKDIR": str(root / "work"),
        "SORTYARD_RESULT": str(root / "result.json"),
    }
    trusted = {**shared, "SORTYARD_STATE": str(root / "state")}
    # A lane secret the agent is meant to have: only the GitHub token is withheld.
    untrusted = {**shared, "MODEL_API_KEY": "model-key-for-the-agent"}
    if token_in == "file":
        (root / "token").write_text(token + "\n")
        trusted["SORTYARD_GITHUB_TOKEN_FILE"] = str(root / "token")
    else:
        trusted["SORTYARD_GITHUB_TOKEN"] = untrusted["SORTYARD_GITHUB_TOKEN"] = token
    return trusted, untrusted


def start_step(step: str, env: dict[str, str], result: pathlib.Path) -> subprocess.Popen[str]:
    """Start one step of the real entry point as its own process, as a container of the pod
    runs beside the others; its result (the termination message) lands in `result`."""
    return subprocess.Popen(
        [sys.executable, "-m", "sortyard.services.worker", step],
        env={**env, "SORTYARD_RESULT": str(result)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
