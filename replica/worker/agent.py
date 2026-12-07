"""The replica's scripted agent: what stands where a lane's agent CLI would (replica only).

The worker entry point (`sortyard-worker agent`) runs it in the item's clone with the brief
text on standard input, as it runs any agent command:

    agent.py build|fix [SECONDS]   wait SECONDS (so the replica can stop the kernel while an
                                   item is being built), then commit one file on the work branch;
                                   then answer what the brief asks (SY-DEC-043, the shipped
                                   one-pass workflow): a build's local proof, from commands it
                                   ran, and a fix's answer to each finding handed in
    agent.py review                answer with an approval, the way a reviewer is asked to

It holds no credential and pushes nothing: the worker's `push` container does that.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import time


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def run(*argv: str) -> str:
    done = subprocess.run(argv, check=True, capture_output=True, text=True)
    return (done.stdout + done.stderr).strip() or "(no output)"


def answers(path: pathlib.Path) -> dict[str, object]:
    """What the brief (SORTYARD_BRIEF, as the worker hands it) asks the answer to carry."""
    import os

    named = os.environ.get("SORTYARD_BRIEF")
    asked = json.loads(pathlib.Path(named).read_text()) if named else {}
    said: dict[str, object] = {}
    if asked.get("proof"):  # the change checked, and the repository's state shown, as run here
        test = [
            sys.executable,
            "-c",
            f"import pathlib; assert pathlib.Path({str(path)!r}).is_file()",
        ]
        said["proof"] = [
            {"what": "tests", "command": " ".join(test), "output": run(*test) + " (passed)"},
            {
                "what": "system",
                "command": "git log -1 --stat",
                "output": run("git", "log", "-1", "--stat"),
            },
        ]
    if isinstance(asked.get("answers"), list):
        said["answers"] = {
            str(f["key"]): {"answer": "fixed"} for f in asked["answers"] if "key" in f
        }
    return said


def main(argv: list[str]) -> int:
    mode = argv[1] if len(argv) > 1 else ""
    brief = sys.stdin.read()
    if mode == "review":
        print("Read the change against the spec.")
        checked, ran = ["the change against the spec"], ["git diff: read"]
        print(json.dumps({"verdict": "approve", "checked": checked, "evidence": ran}))
        return 0
    if mode not in ("build", "fix"):
        print("usage: agent.py build|fix [SECONDS] | review", file=sys.stderr)
        return 2
    time.sleep(float(argv[2]) if len(argv) > 2 else 0)
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    # The branch is in the name and the content, so two items never make the same commit.
    path = pathlib.Path("changes") / (branch.replace("/", "-") + f"-{mode}.txt")
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"{mode} on {branch} by the replica's scripted agent\n\n{brief}")
    git("add", str(path))
    git("commit", "--quiet", "-m", f"{mode}: {branch}")
    if said := answers(path):
        print(json.dumps(said))  # the last line: what the worker reads
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
