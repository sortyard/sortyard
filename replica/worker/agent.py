"""The replica's scripted agent: what stands where a lane's agent CLI would (replica only).

The worker entry point (`sortyard-worker agent`) runs it in the item's clone with the brief
text on standard input, as it runs any agent command:

    agent.py build|fix [SECONDS]   wait SECONDS (so the replica can stop the kernel while an
                                   item is being built), then commit one file on the work branch;
                                   then answer what the brief asks (SY-DEC-043, the shipped
                                   one-pass workflow): a fix's answer to each finding handed in
    agent.py review                under the worker (SORTYARD_PREPARE): prepare the reviewer,
                                   which the worker starts itself (the image's `codex`, which
                                   runs this as `agent.py exec ...`); otherwise, and as that
                                   reviewer: check the brief at its standard input against
                                   the seal the worker gives it (SORTYARD_BRIEF_SHA256,
                                   SORTYARD_BRIEF_BYTES), then answer with an approval,
                                   the way a reviewer is asked to; a brief that is not the sealed
                                   one is answered as tampered (exit 77), with no verdict

It holds no credential and pushes nothing: the worker's `push` container does that.
"""

from __future__ import annotations

import hashlib
import json
import os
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
    if isinstance(asked.get("answers"), list):
        said["answers"] = {
            str(f["key"]): {"answer": "fixed"} for f in asked["answers"] if "key" in f
        }
    return said


def part(data: bytes) -> dict[str, object]:
    return {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def brief_checked(data: bytes) -> bool:
    """Whether `data`, the whole standard input, is the brief the worker sealed (it adds no part
    of its own); the tampered line when it is not."""
    sealed, size = (
        os.environ.get("SORTYARD_BRIEF_SHA256", ""),
        os.environ.get("SORTYARD_BRIEF_BYTES"),
    )
    if size != str(len(data)) or part(data)["sha256"] != sealed:
        found = {"stdin": part(data)["sha256"], "sealed": sealed, "reason": "not the sealed brief"}
        print(json.dumps({"tampered": found}), flush=True)
        return False
    return True


def main(argv: list[str]) -> int:
    mode = argv[1] if len(argv) > 1 else ""
    data = sys.stdin.buffer.read()
    brief = data.decode()
    if mode == "review" and os.environ.get("SORTYARD_PREPARE"):
        # The worker starts the reviewer itself (sy-review-seal-at-stdin): this only prepares,
        # adding nothing to the reviewer's input.
        print(json.dumps({"reviewer": {"added": "", "env": {}}}))
        return 0
    if mode in ("review", "exec"):  # `exec`: run as the reviewer (the image's `codex`)
        if not brief_checked(data):
            return 77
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
