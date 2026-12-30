#!/usr/bin/env python3
"""New tests fail on the base (owner intent I123): a test that passes on the old code proves
nothing.

    python3 new_tests_fail_on_base.py BASE_SHA [HEAD]

Run by CI's one job on a pull request, from the base commit's copy of this file (a pull request
cannot change the guard it is judged by; queue-built pull requests cannot change the workflow
either: the sortyard lane's token has no workflows permission). When the change touches shipped
code (`CODE`: added, changed or deleted there), it must add or change a test file (a pytest file
`tests/**/test_*.py`, `spec/test_*.py`, or a console Vitest file `console/src/**/*.test.ts(x)`),
and at least one such file, run against the base commit, must fail there (the change's acceptance
test). Other test files the change adapted (a fixture moved, a test of removed code deleted) may
pass there; each is named, and none of them may give a usage error, collect nothing or time out:

- the base commit is checked out apart, and only the change's test files and test support
  (`tests/`, and `spec/test_*.py`) are copied in; contracts, schemas and code stay the base's;
- pytest files run in a virtual environment of the base's own install, never the change's (what
  the change installed into the job cannot reach the run), with the console bundle built from
  the base when a selected file reads it; Vitest files run under the base's console install;
- a file fails there when a test of it fails (pytest exit 1, Vitest exit 1), or when it cannot
  be collected against the base (a pytest collection error naming that file: it imports what the
  base lacks). A file that passes there is adapted, not proof; anything else (it collects
  nothing, a usage or internal error, a timeout) is no proof and fails the check.

A change that touches no shipped code (docs, tests alone) is not held to it. Exit status 0 when
the change passes, 1 when it does not; what was found is printed.
"""

from __future__ import annotations

import fnmatch
import json
import os
import pathlib
import subprocess
import sys
import tempfile
from collections.abc import Callable

CODE = ("src/", "charts/", "replica/", "console/")
PYTESTS = ("tests/test_*.py", "tests/*/test_*.py", "spec/test_*.py")
VITESTS = ("console/src/*.test.ts", "console/src/*.test.tsx")
# What one run against the base may take, in seconds, and what installs may.
RUN_SECONDS, INSTALL_SECONDS = 900, 900


def git(*args: str, cwd: pathlib.Path | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def diff(base: str, head: str, which: str) -> list[str]:
    # No rename detection: a rename is its deletion and its addition, so a shipped file moved to
    # a test path still counts as shipped code changed.
    out = git("diff", "--name-only", "--no-renames", f"--diff-filter={which}", f"{base}...{head}")
    return [line for line in out.splitlines() if line]


def matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


def is_support(path: str) -> bool:
    """A test file or test support: copied into the base. Contracts and code are not."""
    return path.startswith("tests/") or matches(path, PYTESTS) or matches(path, VITESTS)


def run(argv: list[str], cwd: pathlib.Path, env: dict[str, str], seconds: int) -> tuple[int, str]:
    try:
        done = subprocess.run(
            argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=seconds, check=False
        )
    except subprocess.TimeoutExpired:
        return -1, "timed out"
    return done.returncode, done.stdout + done.stderr


def broke(out: str) -> bool:
    """Whether the parallel runner itself broke down, which exits 1 as a failing test does."""
    return "Different tests were collected" in out or "crashed while running" in out


def last(text: str) -> str:
    return (text.strip().splitlines() or [""])[-1][:200]


def check(base: str, head: str = "HEAD") -> tuple[bool, list[str]]:
    """Whether the change between `base` and `head` passes, and what was found."""
    # Shipped code: under CODE and not a test file (console/ holds both code and Vitest files).
    touched = [
        p for p in diff(base, head, "ACDMRT") if p.startswith(CODE) and not matches(p, VITESTS)
    ]
    added = diff(base, head, "AMR")
    pytests = [p for p in added if matches(p, PYTESTS)]
    vitests = [p for p in added if matches(p, VITESTS)]
    if not touched:
        return True, ["the change touches no shipped code: not held to new tests"]
    if not (pytests or vitests):
        return False, [f"the change touches code ({', '.join(touched[:5])}) and no test file"]
    said: list[str] = []
    fails, broken = 0, False
    with tempfile.TemporaryDirectory(prefix="base-") as tmp:
        root = pathlib.Path(tmp)
        tree = root / "base"
        git("worktree", "add", "--quiet", "--detach", str(tree), base)
        try:
            for path in added:
                if is_support(path):
                    target = tree / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shown = subprocess.run(
                        ["git", "show", f"{head}:{path}"], check=True, capture_output=True
                    )
                    target.write_bytes(shown.stdout)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "VIRTUAL"))}
            for ran in (
                _pytests(tree, root / "venv", env, pytests, base, said) if pytests else (0, False),
                _vitests(tree, env, vitests, base, said) if vitests else (0, False),
            ):
                fails, broken = fails + ran[0], broken or ran[1]
        finally:
            git("worktree", "remove", "--force", str(tree))
    if not fails and not broken:
        said.append(f"no test file of the change fails on the base {base[:12]}: nothing proves it")
    return fails > 0 and not broken, said


def _pytests(
    tree: pathlib.Path,
    venv: pathlib.Path,
    env: dict[str, str],
    files: list[str],
    base: str,
    said: list[str],
) -> tuple[int, bool]:
    """The pytest files, each run in a virtual environment of the base's own install: how many
    fail there, and whether any gave no verdict."""
    python = venv / "bin" / "python"
    code, out = run([sys.executable, "-m", "venv", str(venv)], tree, env, INSTALL_SECONDS)
    if code == 0:
        install = [str(python), "-m", "pip", "install", "-q", "-e", f"{tree}[dev]"]
        code, out = run(install, tree, env, INSTALL_SECONDS)
    if code != 0:
        said.append(f"the base {base[:12]} could not be installed: {last(out)}")
        return 0, True
    if any("console" in (tree / f).read_text(errors="replace") for f in files):
        built, out = _console(tree, env, build=True)
        if not built:
            said.append(f"the base {base[:12]} console bundle could not be built: {last(out)}")
            return 0, True
    return _verdicts(
        files,
        lambda path: run(
            # In parallel, one process per core, as the test jobs run: one test after another, a
            # change to a dozen large files does not end within the job's limit.
            [str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "auto", path],
            tree,
            env,
            RUN_SECONDS,
        ),
        lambda path, code, out: (
            (code in (1, 2) and f"ERROR collecting {path}" in out) or (code == 1 and not broke(out))
        ),
        base,
        said,
    )


def _verdicts(
    files: list[str],
    runs: Callable[[str], tuple[int, str]],
    failed: Callable[[str, int, str], bool],
    base: str,
    said: list[str],
) -> tuple[int, bool]:
    """Each file run against the base: how many fail there, and whether any gave no verdict."""
    fails, broken = 0, False
    for path in files:
        code, out = runs(path)
        if failed(path, code, out):
            fails += 1
            said.append(f"{path} fails on the base {base[:12]}, as it must ({last(out)})")
        elif code == 0:
            said.append(f"{path} passes on the base {base[:12]}: adapted, not proof ({last(out)})")
        else:
            broken = True
            said.append(
                f"{path} gives no failure (exit {code}) on the base {base[:12]}: proves nothing"
                f" ({last(out)})"
            )
    return fails, broken


def _console(tree: pathlib.Path, env: dict[str, str], *, build: bool) -> tuple[bool, str]:
    console = tree / "console"
    code, out = run(["npm", "ci", "--no-audit", "--no-fund"], console, env, INSTALL_SECONDS)
    if code == 0 and build:
        code, out = run(["npm", "run", "build"], console, env, INSTALL_SECONDS)
    return code == 0, out


def _vitests(
    tree: pathlib.Path, env: dict[str, str], files: list[str], base: str, said: list[str]
) -> tuple[int, bool]:
    """The console's Vitest files, each run under the base's console install."""
    installed, out = _console(tree, env, build=False)
    if not installed:
        said.append(f"the base {base[:12]} console could not be installed: {last(out)}")
        return 0, True
    report = tree / "console" / ".guard-vitest.json"

    def runs(path: str) -> tuple[int, str]:
        report.unlink(missing_ok=True)
        argv = ["npx", "vitest", "run", path.removeprefix("console/"), "--reporter=default"]
        argv += ["--reporter=json", f"--outputFile.json={report}"]
        return run(argv, tree / "console", env, RUN_SECONDS)

    return _verdicts(
        files, runs, lambda path, code, out: code == 1 and vitest_failed(report), base, said
    )


def vitest_failed(report: pathlib.Path) -> bool:
    """Whether Vitest's JSON report shows a test that ran and failed, or the file failing to load
    against the base (a failed suite with no tests, for a reason other than having none). An
    empty file (no test suite found) or a missing report is no verdict."""
    try:
        results = json.loads(report.read_text())
    except (OSError, ValueError):
        return False
    if results.get("numFailedTests", 0) > 0:
        return True
    return any(
        suite.get("status") == "failed"
        and suite.get("message")
        and "No test suite found" not in suite["message"]
        for suite in results.get("testResults", [])
    )


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2):
        print("usage: new_tests_fail_on_base.py BASE_SHA [HEAD]", file=sys.stderr)
        return 2
    ok, said = check(*argv)
    for line in said:
        fine = ok or "as it must" in line or "adapted, not proof" in line
        print(line if fine else f"::error::{line}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
