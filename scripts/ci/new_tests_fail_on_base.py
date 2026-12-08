#!/usr/bin/env python3
"""New tests fail on the base (owner intent I123): a test that passes on the old code proves
nothing.

    python3 new_tests_fail_on_base.py BASE_SHA [HEAD]

Run by CI's one job on a pull request, from the base commit's copy of this file (a pull request
cannot change the guard it is judged by). When the change touches code (`CODE`: src/, charts/,
replica/), it must add or change a test file (`tests/**/test_*.py`, `spec/test_*.py`), and each
such file, run against the base commit with the change's own test files and helpers copied in,
must fail there: at least one of its tests fails or errors. A file that passes, or collects
nothing, on the base proves nothing and fails the check. A change that touches no code (docs,
tests alone) is not held to it.

Exit status 0 when the change passes the check, 1 when it does not; what was found is printed.
"""

from __future__ import annotations

import fnmatch
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

CODE = ("src/", "charts/", "replica/")
TESTS = ("tests/test_*.py", "tests/*/test_*.py", "spec/test_*.py")
# What a test run against the base may take, in seconds, per file.
FILE_SECONDS = 600


def git(*args: str, cwd: pathlib.Path | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def changed(base: str, head: str) -> list[str]:
    """The files the change adds, modifies or renames into place (not the ones it deletes)."""
    out = git("diff", "--name-only", "--diff-filter=AMR", f"{base}...{head}")
    return [line for line in out.splitlines() if line]


def is_test(path: str) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in TESTS)


def check(base: str, head: str = "HEAD") -> tuple[bool, list[str]]:
    """Whether the change between `base` and `head` passes, and what was found."""
    files = changed(base, head)
    touched = [path for path in files if path.startswith(CODE)]
    tests = [path for path in files if is_test(path)]
    if not touched:
        return True, ["the change touches no code: not held to new tests"]
    if not tests:
        return False, [f"the change touches code ({', '.join(touched[:5])}) and no test file"]
    said, ok = [], True
    with tempfile.TemporaryDirectory(prefix="base-") as tmp:
        tree = pathlib.Path(tmp) / "base"
        git("worktree", "add", "--quiet", "--detach", str(tree), base)
        try:
            # The change's test files and their helpers, as the change has them.
            for path in files:
                if path.startswith(("tests/", "spec/")):
                    target = tree / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(subprocess.run(
                        ["git", "show", f"{head}:{path}"], check=True, capture_output=True
                    ).stdout)  # fmt: skip
            env = {**os.environ, "PYTHONPATH": str(tree / "src")}
            env.pop("SORTYARD_REQUIRE_CONSOLE", None)  # the base has no console bundle built
            for path in tests:
                run = subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", path],
                    cwd=tree,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=FILE_SECONDS,
                    check=False,
                )
                last = (run.stdout.strip().splitlines() or [""])[-1]
                if run.returncode in (0, 5):  # passed, or collected nothing
                    ok = False
                    said.append(f"{path} passes on the base {base[:12]}: proves nothing ({last})")
                else:
                    said.append(f"{path} fails on the base {base[:12]}, as it must ({last})")
        finally:
            git("worktree", "remove", "--force", str(tree))
            shutil.rmtree(tree, ignore_errors=True)
    return ok, said


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2):
        print("usage: new_tests_fail_on_base.py BASE_SHA [HEAD]", file=sys.stderr)
        return 2
    ok, said = check(*argv)
    for line in said:
        print(line if ok else f"::error::{line}" if "passes" in line or "no test" in line else line)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
