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
import threading
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sortyard.harness import CAPACITY, CAPACITY_KEY, DONE, LIMIT, MODELS, STATS

SCENARIOS = ("done", "no-change", "capacity", "stats")
BRANCH = "sy/conformance"
TOKEN = "ghs_conformance0dummy1token"  # never a real credential
STEP_SECONDS = 600
# The most evidence the judge keeps; what the agent step sends past it is drained and dropped.
EVIDENCE_LIMIT = 1 << 20


def _environ() -> dict[str, str]:
    """This process's environment without any Git override (`GIT_DIR`, `GIT_INDEX_FILE`,
    `GIT_WORK_TREE`, `GIT_OBJECT_DIRECTORY`, config parameters, ...): every `GIT_*` name goes, so
    no git this run starts (its setup, the worker's steps and the harness under them, the
    judge's reads of the remote) reaches a repository or index outside the disposable ones."""
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _git(*args: str, cwd: pathlib.Path) -> str:
    env = {
        **_environ(),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "conformance",
        "GIT_AUTHOR_EMAIL": "conformance@example.invalid",
        "GIT_COMMITTER_NAME": "conformance",
        "GIT_COMMITTER_EMAIL": "conformance@example.invalid",
    }
    done = subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)
    return done.stdout.decode(errors="replace").strip()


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
        env={**_environ(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
        capture_output=True,
        check=False,
    )
    return done.stdout.decode(errors="replace").strip() or None


def _envs(root: pathlib.Path, brief: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """The environments of the steps holding the (dummy) token and of the agent step."""
    for directory in ("work", "state", "seal", "verify"):
        (root / directory).mkdir()
    (root / "brief.json").write_text(json.dumps(brief))
    (root / "token").write_text(TOKEN + "\n")
    shared = {
        **{k: v for k, v in _environ().items() if not k.startswith("SORTYARD_")},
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


def _step(step: str, env: Mapping[str, str]) -> subprocess.CompletedProcess[bytes]:
    """Run a worker step; its output (the harness's raw bytes among it) is never decoded."""
    return subprocess.run(
        [sys.executable, "-m", "sortyard.services.worker", step],
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=STEP_SECONDS,
        check=False,
    )


def _packed_at(heard: bytes | None) -> int | None:
    """The size the push step says, on its evidence descriptor (never in its log or result), it
    packed the stats against: the worker's `PACKED_KEY`, a whole number, else None."""
    from sortyard.services.worker import PACKED_KEY

    try:
        said = json.loads(heard.decode()) if heard else None
    except ValueError:
        return None
    at = said.get(PACKED_KEY) if isinstance(said, Mapping) else None
    return at if isinstance(at, int) and not isinstance(at, bool) and at >= 0 else None


def _drain(judge: socket.socket, heard: bytearray) -> None:
    """Read the judge's end of the evidence socket to its end, keeping at most EVIDENCE_LIMIT
    bytes: run in a thread while the agent step runs, so the step never blocks on a full
    socket buffer."""
    try:
        while chunk := judge.recv(65536):
            if len(heard) <= EVIDENCE_LIMIT:
                heard += chunk
    except OSError:
        pass


def _heard_while(
    argv: Sequence[str], env: Mapping[str, str], judge: socket.socket, worker: socket.socket
) -> tuple[int, bytes]:
    """Run `argv` with `worker`'s descriptor passed to it, draining `judge` meanwhile; its exit
    status and what it sent (nothing when it sent more than EVIDENCE_LIMIT)."""
    heard = bytearray()
    reader = threading.Thread(target=_drain, args=(judge, heard), daemon=True)
    reader.start()
    try:
        process = subprocess.Popen(
            list(argv),
            env=dict(env),
            pass_fds=(worker.fileno(),),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    finally:
        worker.close()  # the step's copy is the only one left: its exit ends the stream
    try:
        status = process.wait(timeout=STEP_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        status = process.wait()
    reader.join(timeout=10)
    if reader.is_alive():  # something else holds the step's end: what was heard is not whole
        judge.shutdown(socket.SHUT_RDWR)
        reader.join()
        return status, b""
    return status, bytes(heard) if len(heard) <= EVIDENCE_LIMIT else b""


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
    root = pathlib.Path(root).resolve()  # file:// URLs need it absolute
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
        agent = [sys.executable, "-m", "sortyard.services.worker", "agent"]
        ended, heard = _heard_while(agent, env, judge, worker)
    finally:
        worker.close()
        judge.close()
    try:
        evidence: Any = json.loads(heard.decode()) if heard else None
    except ValueError:
        evidence = None
    harness_head = _git("rev-parse", "HEAD", cwd=clone)

    judge, worker = socket.socketpair()
    try:  # push says on its own descriptor the size it packed the stats against
        env = {**trusted, "SORTYARD_CONFORMANCE_FD": str(worker.fileno())}
        push = [sys.executable, "-m", "sortyard.services.worker", "push"]
        push_exit, said = _heard_while(push, env, judge, worker)
    finally:
        worker.close()
        judge.close()
    result = _result(root)
    remote_after = remote_ref(bare)
    report.update(
        result=result,
        push_exit=push_exit,
        packed_at=_packed_at(said),
        start=start,
        harness_head=harness_head,
        remote_before=remote_before,
        remote_after=remote_after,
        evidence=evidence,
    )
    if ended != 0:
        breaches.append(f"the agent step exited {ended}")
    if not isinstance(evidence, Mapping):
        breaches.append("the agent step reported no evidence: the command did not run")
        return report
    if not isinstance(result, Mapping):
        breaches.append("push left no result")
        return report
    _judge(scenario, evidence, result, report, breaches)
    return report


def _size(result: Mapping[str, Any]) -> int:
    return len(json.dumps(result, separators=(",", ":")).encode())


def _packed(
    result: Mapping[str, Any], stats: Mapping[str, Any], at: int | None = None
) -> dict[str, Any] | None:
    """The stats the worker's packing keeps in `result` (services.worker._with_stats): all of
    them when they fit its budget, else without the command-class numbers (`cmd_*`), else
    without the model names too, else none. Measured at `at`, the size the push step says it
    packed them against (`PACKED_KEY`, on its evidence descriptor), since `_fit` may have
    shortened the result after; without it, on the result without its stats and the branch the
    worker adds after."""
    from sortyard.services.worker import RESULT_BUDGET

    base = {key: value for key, value in result.items() if key not in ("stats", "branch")}
    if at is None:
        at = _size(base)

    def fits(kept: Mapping[str, Any]) -> bool:
        # `{...}` packed with `,"stats":{...}` before its closing brace.
        return at + len(',"stats":') + _size(kept) <= RESULT_BUDGET

    base_stats = {k: v for k, v in stats.items() if not k.startswith("cmd_")}
    numbers = {k: v for k, v in base_stats.items() if k != MODELS}
    for kept in (dict(stats), base_stats, numbers):
        if not kept:
            return None
        if fits(kept):
            return kept
    return None


def _expected(status: str, line: str, start: str, harness_head: str) -> str:
    """The outcome the observed exit, answer and commit give a build under the contract."""
    if status == DONE:
        return "built" if harness_head != start else "no-change"
    if status == CAPACITY and _capacity_line(line) is not None:
        return "capacity"
    return "failed"


def _judge(
    scenario: str,
    evidence: Mapping[str, Any],
    result: Mapping[str, Any],
    seen: Mapping[str, Any],
    breaches: list[str],
) -> None:
    """Add to `breaches` each way the evidence fails the scenario, and each way the result,
    push's exit and the remote ref disagree with the evidence or with each other."""
    status, line = str(evidence.get("status")), str(evidence.get("last_line") or "")
    outcome, head = result.get("outcome"), result.get("head")
    push_exit, start, harness_head = seen["push_exit"], seen["start"], seen["harness_head"]
    before, after = seen["remote_before"], seen["remote_after"]
    committed = harness_head != start

    # What the scenario asks of the command.
    wanted = CAPACITY if scenario == "capacity" else DONE
    if status != wanted:
        breaches.append(f"the command exited {status[:60]}; scenario {scenario} expects {wanted}")
    if scenario == "done" and status == DONE and not committed:
        breaches.append("scenario done: the command committed nothing, so the result is not built")
    if scenario == "no-change" and committed:
        breaches.append("scenario no-change: the command committed, so the result is not no-change")
    if status == CAPACITY and _capacity_line(line) is None:
        breaches.append(f"the command exited {CAPACITY} with no capacity line last")
    for name in evidence.get("rejected") or ():
        why = "is not a stats name" if name not in STATS else "is not a whole number in range"
        if name == MODELS:
            why = "is not a list of names within its limit"
        breaches.append(f"stats field {name} {why}")
    disposition = evidence.get("stats")
    if disposition == "unreadable":
        breaches.append("the stats file could not be read as a JSON object")
    accepted = evidence.get("accepted")
    accepted = accepted if isinstance(accepted, Mapping) else {}
    if scenario == "stats" and not accepted and disposition != "unreadable":
        breaches.append("scenario stats: the command reported no stats")

    # The worker's outcome, push's exit and the remote ref, against the evidence.
    expected = _expected(status, line, start, harness_head)
    if outcome != expected:
        why = f": {str(result.get('reason'))[:200]}" if outcome == "failed" else ""
        breaches.append(f"the result is {outcome}{why}, where the evidence gives {expected}")
    # One rule for every outcome: push's exit 0 is the only success, and the head the result
    # says was pushed (`pushed`; none, the work ref untouched) is the remote ref read here.
    if (push_exit != 0) != (outcome == "failed"):
        breaches.append(f"push exited {push_exit} with the result {outcome}")
    claim = result.get("pushed")
    if after != (claim if claim is not None else before):
        said = f"pushed {claim}" if claim is not None else f"pushed nothing (it was {before})"
        breaches.append(f"the remote work ref is {after}, where the {outcome} result {said}")
    if outcome == "built":
        if not (head == harness_head == claim):
            breaches.append(
                f"the built head {head}, the harness's commit {harness_head} and the pushed "
                f"head {claim} disagree"
            )
    elif outcome in ("no-change", "capacity") and head != start:
        breaches.append(f"the {outcome} result is not at the clone's starting head")
    if outcome == "failed" and claim is not None:
        if status != LIMIT or claim != harness_head:
            breaches.append(
                f"the failed result names the pushed head {claim}, which exit {status[:60]}"
                " and the harness's commit do not give"
            )
    elif outcome != "built" and claim is not None:
        breaches.append(f"the {outcome} result names a pushed head {claim}: it pushes nothing")
    if outcome == "capacity":
        capacity = _capacity_line(line)
        if capacity is not None and result.get("reset") != _utc(capacity.get("reset")):
            breaches.append("the capacity result's reset is not the line's, in UTC")

    # Stats: the command's accepted numbers under the worker's own (which take precedence),
    # packed as the worker packs a result.
    own = evidence.get("own")
    merged = {**accepted, **(own if isinstance(own, Mapping) else {})}
    stats = result.get("stats")
    carried = dict(stats) if isinstance(stats, Mapping) else None
    at = seen.get("packed_at")
    packed = _packed(result, merged, at if isinstance(at, int) else None) if merged else None
    if carried != packed:
        for name in sorted({*(packed or {}), *(carried or {})}):
            if (packed or {}).get(name) != (carried or {}).get(name):
                kept, held = (packed or {}).get(name), (carried or {}).get(name)
                breaches.append(
                    f"stats field {name} is not carried in the result as the worker keeps it "
                    f"(the result holds {held}, the worker keeps {kept})"
                )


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
        report = run(command, args.scenario, pathlib.Path(args.root).resolve())
    else:
        with tempfile.TemporaryDirectory(prefix="sortyard-conformance-") as root:
            report = run(command, args.scenario, pathlib.Path(root) / "run")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if not report["breaches"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
