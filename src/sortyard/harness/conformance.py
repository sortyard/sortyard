"""Check a harness command against the agent command contract (`sortyard.harness`).

`run(argv, scenario, root)` runs the command through the real worker entry point as a Job's pod
does: `sortyard-worker clone`, `agent` and `push` as separate processes, against a disposable
bare repository under `root` cloned over file://. The judge (this module) records the clone's
starting head and reads the remote work ref itself, before and after. The `agent` step alone is
handed a socket descriptor (`SORTYARD_CONFORMANCE_FD`, closed before the command's program is
executed) on which it reports what it observed: the command's exit status, the last line of its
attested answer, and its one post-cleanup read of the stats file (how it went, the numbers kept,
the names it dropped). The stats file is never reopened here. The run conforms exactly when that
evidence meets the scenario and the worker's push exit and result agree with it and with the
remote ref; each disagreement is a breach.

    python -m sortyard.harness.conformance --scenario <name> -- <argv...>

prints `{"scenario", "result", "breaches", ...}` as JSON and exits 0 only when there is no
breach.

Trust (R10): the local run is cooperative. The supplied command, its descendants and the host
toolchain share this user's filesystem permissions, so run it only on disposable data and with
no real credential; the token it gets is a dummy, and the remote is a directory under `root`.
The production boundary (the agent's user, mounts and sealing key) is not exercised here.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sortyard.harness import CAPACITY, CAPACITY_KEY, DONE, STATS

SCENARIOS = ("done", "no-change", "capacity", "stats")
BRANCH = "sy/conformance"
TOKEN = "ghs_conformance0dummy1token"  # never a real credential
STEP_SECONDS = 600
# The stats the worker sets itself, which take precedence over the command's.
OWN_STATS = ("duration_ms", "agent_seconds", "max_turns", "max_tool_calls")


def _git(*args: str, cwd: pathlib.Path) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "conformance",
        "GIT_AUTHOR_EMAIL": "conformance@example.invalid",
        "GIT_COMMITTER_NAME": "conformance",
        "GIT_COMMITTER_EMAIL": "conformance@example.invalid",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _remote(root: pathlib.Path, hooks: Mapping[str, str] | None) -> pathlib.Path:
    """A bare repository with one commit on main, and the given git hooks (name: script)."""
    bare = root / "remote.git"
    bare.mkdir(parents=True)
    _git("init", "--quiet", "--bare", "--initial-branch=main", ".", cwd=bare)
    seed = root / "seed"
    seed.mkdir()
    _git("init", "--quiet", "--initial-branch=main", ".", cwd=seed)
    (seed / "README.md").write_text("seed\n")
    _git("add", "README.md", cwd=seed)
    _git("commit", "--quiet", "-m", "seed", cwd=seed)
    _git("push", "--quiet", bare.as_uri(), "main", cwd=seed)
    for name, script in (hooks or {}).items():
        hook = bare / "hooks" / name
        hook.write_text(script)
        hook.chmod(0o755)
    return bare


def remote_ref(bare: pathlib.Path, branch: str = BRANCH) -> str | None:
    """The work ref on the bare repository, read by the judge itself; None when absent."""
    done = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"],
        cwd=bare,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.strip() or None


def _envs(root: pathlib.Path, brief: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """The environments of the steps holding the (dummy) token and of the agent step."""
    for directory in ("work", "state", "seal", "verify"):
        (root / directory).mkdir()
    (root / "brief.json").write_text(json.dumps(brief))
    (root / "token").write_text(TOKEN + "\n")
    shared = {
        **{k: v for k, v in os.environ.items() if not k.startswith("SORTYARD_")},
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "SORTYARD_BRIEF": str(root / "brief.json"),
        "SORTYARD_WORKDIR": str(root / "work"),
        "SORTYARD_RESULT": str(root / "result.json"),
        "SORTYARD_SEAL_DIR": str(root / "seal"),
    }
    trusted = {
        **shared,
        "SORTYARD_STATE": str(root / "state"),
        "SORTYARD_VERIFY_DIR": str(root / "verify"),
        "SORTYARD_GITHUB_TOKEN_FILE": str(root / "token"),
    }
    return trusted, shared


def _step(
    step: str, env: Mapping[str, str], pass_fds: Sequence[int] = ()
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "sortyard.services.worker", step],
        env=dict(env),
        pass_fds=tuple(pass_fds),
        capture_output=True,
        text=True,
        timeout=STEP_SECONDS,
        check=False,
    )


def _result(root: pathlib.Path) -> Any:
    """The step's result (its termination message's last line, as the lane reads it)."""
    from sortyard.lane.jobs import result_line

    try:
        return json.loads(result_line((root / "result.json").read_text()))
    except (OSError, ValueError):
        return None


def _utc(reset: Any) -> str | None:
    """A reset time with its offset in UTC; None when it is not one."""
    try:
        moment = datetime.fromisoformat(reset) if isinstance(reset, str) else None
        return moment.astimezone(UTC).isoformat() if moment and moment.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _capacity_line(line: str) -> Mapping[str, Any] | None:
    try:
        said = json.loads(line) if line else None
    except ValueError:
        return None
    capacity = said.get(CAPACITY_KEY) if isinstance(said, Mapping) else None
    return capacity if isinstance(capacity, Mapping) else None


def run(
    argv: Sequence[str],
    scenario: str,
    root: pathlib.Path | str,
    *,
    hooks: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run `argv` as the agent command of a build in `scenario` under `root` (a new or empty
    directory, disposable); the worker's result and the breaches of the contract, empty when
    the command conforms. `hooks` are git hooks for the bare remote (a fixture's, to make the
    push fail)."""
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}: one of {', '.join(SCENARIOS)}")
    root = pathlib.Path(root)
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError(f"{root} is not empty")
    bare = _remote(root, hooks)
    brief = {
        "version": 1,
        "mode": "build",
        "tenant": "conformance",
        "item": "CONFORMANCE-1",
        "dispatch": 1,
        "repository": "conformance/harness",
        "clone_url": bare.as_uri(),
        "base": "main",
        "branch": BRANCH,
        "spec": {"outcome": f"harness conformance, scenario {scenario}"},
        "agent": [str(part) for part in argv],
        "text": f"Conformance run, scenario {scenario}.\n",
    }
    trusted, untrusted = _envs(root, brief)
    breaches: list[str] = []
    report: dict[str, Any] = {"scenario": scenario, "result": None, "breaches": breaches}
    remote_before = remote_ref(bare)

    cloned = _step("clone", trusted)
    if cloned.returncode != 0:
        report["result"] = _result(root)
        breaches.append(f"clone exited {cloned.returncode}: the run could not start")
        return report
    clone = root / "work" / "clone"
    start = _git("rev-parse", "HEAD", cwd=clone)

    judge, worker = socket.socketpair()
    try:
        env = {**untrusted, "SORTYARD_CONFORMANCE_FD": str(worker.fileno())}
        ended = _step("agent", env, pass_fds=(worker.fileno(),))
        worker.close()
        judge.settimeout(10)
        heard = b""
        try:
            while chunk := judge.recv(65536):
                heard += chunk
        except OSError:
            pass
    finally:
        worker.close()
        judge.close()
    try:
        evidence: Any = json.loads(heard.decode()) if heard else None
    except ValueError:
        evidence = None
    harness_head = _git("rev-parse", "HEAD", cwd=clone)

    pushed = _step("push", trusted)
    result = _result(root)
    remote_after = remote_ref(bare)
    report.update(
        result=result,
        push_exit=pushed.returncode,
        start=start,
        harness_head=harness_head,
        remote_before=remote_before,
        remote_after=remote_after,
        evidence=evidence,
    )
    if ended.returncode != 0:
        breaches.append(f"the agent step exited {ended.returncode}")
    if not isinstance(evidence, Mapping):
        breaches.append("the agent step reported no evidence: the command did not run")
        return report
    if not isinstance(result, Mapping):
        breaches.append("push left no result")
        return report
    _judge(scenario, evidence, result, report, breaches)
    return report


def _judge(
    scenario: str,
    evidence: Mapping[str, Any],
    result: Mapping[str, Any],
    seen: Mapping[str, Any],
    breaches: list[str],
) -> None:
    """Add to `breaches` each way the evidence, the result, push's exit and the remote ref
    fail the scenario or disagree with each other."""
    status, line = str(evidence.get("status")), str(evidence.get("last_line") or "")
    outcome, head = result.get("outcome"), result.get("head")
    push_exit, start, harness_head = seen["push_exit"], seen["start"], seen["harness_head"]
    before, after = seen["remote_before"], seen["remote_after"]
    expected = CAPACITY if scenario == "capacity" else DONE
    if status != expected:
        breaches.append(f"the command exited {status[:60]}; scenario {scenario} expects {expected}")
    # Push's exit says failed exactly when the result does.
    if (push_exit != 0) != (outcome == "failed"):
        breaches.append(f"push exited {push_exit} with the result {outcome}")
    if outcome == "failed":
        breaches.append(f"the result is failed: {str(result.get('reason'))[:200]}")
        if after != before:
            breaches.append("the result is failed yet the remote work ref moved")
    # Stats: every name the worker dropped is a breach, by name only; the kept ones are in the
    # result unless the worker's own numbers take their place.
    for name in evidence.get("rejected") or ():
        why = "is not a stats name" if name not in STATS else "is not a whole number in range"
        breaches.append(f"stats field {str(name)[:80]} {why}")
    accepted = evidence.get("accepted") or {}
    stats = result.get("stats")
    carried: Mapping[str, Any] = stats if isinstance(stats, Mapping) else {}
    for name, value in accepted.items():
        if name not in OWN_STATS and carried.get(name) != value:
            breaches.append(f"stats field {name} is not carried in the result")
    for name in evidence.get("rejected") or ():
        if name not in STATS and name in carried:
            breaches.append(f"stats field {str(name)[:80]} reached the result")
    disposition = evidence.get("stats")
    if disposition == "unreadable":
        breaches.append("the stats file could not be read as a JSON object")
    if scenario == "stats" and not accepted and disposition != "unreadable":
        breaches.append("scenario stats: the command reported no stats")
    if scenario == "capacity":
        capacity = _capacity_line(line)
        if status == CAPACITY and capacity is None:
            breaches.append(f"the command exited {CAPACITY} with no capacity line last")
        elif (
            capacity is not None
            and outcome == "capacity"
            and result.get("reset") != _utc(capacity.get("reset"))
        ):
            breaches.append("the capacity result's reset is not the line's, in UTC")
        if outcome == "capacity" and head != start:
            breaches.append("the capacity result is not at the clone's starting head")
        if after != before:
            breaches.append("the remote work ref moved on a capacity exit")
        return
    if outcome == "built":
        if head != harness_head or after != head:
            breaches.append(
                f"the built head {head}, the harness's commit {harness_head} and the remote "
                f"tip {after} disagree"
            )
    elif outcome == "no-change":
        if head != start:
            breaches.append("the no-change result is not at the clone's starting head")
        if after != before:
            breaches.append("the remote work ref moved on a no-change result")
    if scenario == "done" and outcome not in ("built", "failed"):
        breaches.append(f"scenario done: the result is {outcome}, not built")
    if scenario == "no-change" and outcome not in ("no-change", "failed"):
        breaches.append(f"scenario no-change: the result is {outcome}, not no-change")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sortyard.harness.conformance",
        description="Run a harness command through sortyard-worker and check it conforms.",
    )
    parser.add_argument("--scenario", required=True, choices=SCENARIOS)
    parser.add_argument("--root", help="an empty directory for the run (default: a temporary)")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- <argv...>")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no harness command given after --")
    if args.root:
        report = run(command, args.scenario, pathlib.Path(args.root))
    else:
        with tempfile.TemporaryDirectory(prefix="sortyard-conformance-") as root:
            report = run(command, args.scenario, pathlib.Path(root) / "run")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if not report["breaches"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
