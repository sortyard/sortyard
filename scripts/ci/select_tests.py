#!/usr/bin/env python3
"""The tests a pull request runs (owner intent I150): the tests of what changed, or the whole suite
when what changed cannot be traced to tests.

    python3 select_tests.py BASE [HEAD] [--shard K/N | --summary]

Run from the repository's root (the checkout of HEAD). CI runs the base commit's copy of this
file, as it does the I123 guard, so a pull request cannot change the rule it is judged by; only
a base from before the selector existed takes the change's copy.

The pull request's CI runs lint, typecheck and the console checks whole, and the pytest files
this selects. The full suite runs off the pull request's path: on every push to main and nightly
(`ci.yml` job `full-suite`), and a red run there goes to the red-main service.

The rule, on the files `git diff --no-renames BASE...HEAD` names (added, changed or deleted):

1. The whole suite (`all`) when any changed file is one the tests cannot be traced from
   (`FULL_SUITE`): the workflows and the CI scripts (this file included), the install
   (`pyproject.toml`, `MANIFEST.in`), any `conftest.py`, test data under `tests/` that is not a
   Python file (contracts, fixtures, state tables), the kernel (`src/sortyard/kernel/`), the
   migrations (`charts/sortyard/migrations/`), the spec's schemas and OpenAPI (`spec/`, not its
   tests), a Python file under `src/` or `tests/` that was deleted (what imported it is no
   longer in the head's imports) or that does not parse.
2. Otherwise each changed file names modules or paths:
   - a Python file under `src/` or `tests/` is its module (`sortyard.lane.github`,
     `tests.fake_github`); any other file under `src/sortyard/` stands for every module of its
     directory (package data is read by its package);
   - every changed file also names its top-level path component (`src`, `charts`, `console`,
     `docs`, `README.md`, ...).
3. A test file (`tests/test_*.py`, `tests/*/test_*.py`) is selected when it was changed, when it
   depends, directly or through other modules, on a changed module, or when its source names a
   changed top-level path component as a quoted path piece (`"charts"`, `"docs/`, `/README.md"`:
   tests that read files by path, the source tree included). A module depends on what it
   imports (absolute and relative imports, the parent packages included), on any module whose
   dotted name its source spells out (`"sortyard.lane.github.Token"` in a patch target, `-m
   sortyard.services.api`), on the module behind any console script it names in quotes
   (`"sortyard-api"`, `[project.scripts]`) and on the targets of any entry-point group it names
   (`"sortyard.auth_providers"`, `[project.entry-points]`).
4. No test file selected: `none` (a change to docs alone, say). Spec tests (`pytest spec`) and
   the agent worker's tests (`worker/tests`) are not selected here: CI runs them whole on every
   pull request.

The selection runs in one parallel job per `PER_SHARD` files, at most `MAX_SHARDS`. Each job
collects every selected file and runs the tests whose pytest node id hashes to it (this file
loaded as a pytest plugin, `-p select_tests`, with SORTYARD_TEST_SHARD=K/N): every job deals the
same, and one file's slow tests are spread over the jobs.

Output: with `--summary`, one JSON object `{"mode", "reason", "count", "shards", "tests"}`;
with `--shard K/N`, the selected test files, one per line, once N is checked against the count
the summary gave. Exit status 2 on a usage error.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import math
import os
import pathlib
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Mapping
from typing import Any

ROOT = pathlib.Path.cwd()

# Changed files no import or path traces to tests: any one runs the whole suite.
FULL_SUITE = (
    ".github/*",
    "scripts/ci/*",
    "pyproject.toml",
    "MANIFEST.in",
    "conftest.py",
    "*/conftest.py",
    "src/sortyard/kernel/*",
    "charts/sortyard/migrations/*",
    "spec/*",
)
# Under spec/, its tests are not data: CI runs `pytest spec` whole.
SPEC_TESTS = ("spec/test_*.py",)
TEST_FILES = ("tests/test_*.py", "tests/*/test_*.py")
PER_SHARD, MAX_SHARDS = 40, 4
SHARD_ENV = "SORTYARD_TEST_SHARD"
DOTTED = re.compile(r"\bsortyard(?:\.[A-Za-z_]\w*)+")


def git(*args: str, cwd: pathlib.Path = ROOT) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def paths(out: str) -> list[str]:
    """Paths git listed with -z: NUL-separated and never quoted."""
    return sorted({path for path in out.split("\0") if path})


def changed_files(base: str, head: str, cwd: pathlib.Path = ROOT) -> list[str]:
    return paths(git("diff", "-z", "--name-only", "--no-renames", f"{base}...{head}", cwd=cwd))


def tracked_files(cwd: pathlib.Path = ROOT) -> list[str]:
    return paths(git("ls-files", "-z", cwd=cwd))


def matches(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


def is_test_file(path: str) -> bool:
    return matches(path, TEST_FILES)


def module_of(path: str) -> str | None:
    """The module a Python file under src/ or tests/ is, or None."""
    if not path.endswith(".py"):
        return None
    if path.startswith("src/"):
        parts = path.removeprefix("src/").removesuffix(".py").split("/")
    elif path.startswith("tests/"):
        parts = path.removesuffix(".py").split("/")
    else:
        return None
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else None


def needs_full_suite(path: str, root: pathlib.Path) -> str | None:
    """Why this changed file runs the whole suite, or None."""
    if module_of(path) is not None and not (root / path).exists():
        return f"{path} was deleted"
    if matches(path, FULL_SUITE) and not matches(path, SPEC_TESTS):
        return f"{path} cannot be traced to tests"
    if path.startswith("tests/") and not path.endswith(".py"):
        return f"{path} is test data"
    if path.endswith(".py") and module_of(path) is not None and (root / path).exists():
        try:
            ast.parse((root / path).read_text(), path)
        except (SyntaxError, UnicodeDecodeError, ValueError):
            return f"{path} does not parse"
    return None


class Project:
    """The Python modules under src/ and tests/ at the head, and what each depends on."""

    def __init__(self, root: pathlib.Path, files: Iterable[str]) -> None:
        self.root = root
        self.files = sorted(files)
        self.modules: dict[str, str] = {}  # module -> path
        for path in self.files:
            module = module_of(path)
            if module is not None:
                self.modules[module] = path
        pyproject = tomllib.loads((root / "pyproject.toml").read_text())
        project = pyproject.get("project", {})
        self.scripts = {
            name: target.split(":")[0] for name, target in project.get("scripts", {}).items()
        }
        self.groups = {
            group: sorted({target.split(":")[0] for target in entries.values()})
            for group, entries in project.get("entry-points", {}).items()
        }
        self.text: dict[str, str] = {
            module: (root / path).read_text(errors="replace")
            for module, path in self.modules.items()
        }
        self.depends = {module: self._depends(module) for module in self.modules}

    def known(self, name: str) -> set[str]:
        """The known modules a dotted name brings in: its longest known prefix and that
        module's parent packages (importing a module runs every package above it)."""
        parts = name.split(".")
        for end in range(len(parts), 0, -1):
            candidate = ".".join(parts[:end])
            if candidate in self.modules:
                return {".".join(parts[:i]) for i in range(1, end + 1)} & set(self.modules)
        return set()

    def _imports(self, module: str) -> set[str]:
        path = self.modules[module]
        try:
            tree = ast.parse(self.text[module], path)
        except (SyntaxError, ValueError):
            return set()
        package = module if path.endswith("__init__.py") else module.rpartition(".")[0]
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    anchor = package.split(".")
                    anchor = anchor[: len(anchor) - (node.level - 1)] if node.level > 1 else anchor
                    stem = ".".join([*anchor, *([node.module] if node.module else [])])
                else:
                    stem = node.module or ""
                names.add(stem)
                names.update(f"{stem}.{alias.name}" for alias in node.names)
        return names

    def _depends(self, module: str) -> set[str]:
        text = self.text[module]
        names = self._imports(module) | set(DOTTED.findall(text))
        for script, target in self.scripts.items():
            if f'"{script}"' in text or f"'{script}'" in text:
                names.add(target)
        for group, targets in self.groups.items():
            if group in text:
                names.update(targets)
        found: set[str] = set()
        for name in names:
            found |= self.known(name)
        found.discard(module)
        return found

    def dependents(self, changed: set[str]) -> set[str]:
        """Every module that depends on a changed module, directly or through others (the
        changed ones included)."""
        users: dict[str, set[str]] = {}
        for module, deps in self.depends.items():
            for dep in deps:
                users.setdefault(dep, set()).add(module)
        seen = set(changed)
        todo = list(changed)
        while todo:
            for user in users.get(todo.pop(), ()):
                if user not in seen:
                    seen.add(user)
                    todo.append(user)
        return seen

    def names_path(self, module: str, component: str) -> bool:
        """Whether the module's source names a top-level path component as a quoted path
        piece: "charts", 'docs/..., .../README.md"."""
        piece = re.escape(component)
        return re.search(rf"[\"'/]{piece}[\"'/]", self.text[module]) is not None


def select(changed: list[str], root: pathlib.Path, files: list[str]) -> dict[str, object]:
    """The selection for these changed files at this head: mode, reason and test files."""
    every = sorted(path for path in files if is_test_file(path))
    for path in changed:
        why = needs_full_suite(path, root)
        if why is not None:
            return {"mode": "all", "reason": why, "tests": every}
    project = Project(root, files)
    modules: set[str] = set()
    components: set[str] = set()
    for path in changed:
        module = module_of(path)
        if module is not None:
            modules.add(module)
        elif path.startswith("src/sortyard/"):
            folder = path.rpartition("/")[0]
            package = module_of(folder + "/__init__.py")
            modules.update(
                m
                for m, p in project.modules.items()
                if p.rpartition("/")[0] == folder or m == package
            )
        components.add(path.split("/", 1)[0])
    reached = project.dependents(modules)
    tests = sorted(
        path
        for path in every
        if path in changed
        or (module := module_of(path)) in reached
        or any(project.names_path(str(module), c) for c in components)
    )
    if not tests:
        return {"mode": "none", "reason": "no test file depends on the change", "tests": []}
    why = f"{len(tests)} test files depend on the change"
    return {"mode": "some", "reason": why, "tests": tests}


def shard_count(tests: list[str]) -> int:
    """How many parallel jobs run these test files: one per `PER_SHARD` files, at most
    `MAX_SHARDS` (none for none)."""
    return min(MAX_SHARDS, math.ceil(len(tests) / PER_SHARD))


def in_shard(nodeid: str, k: int, n: int) -> bool:
    """Whether the test with this pytest node id runs in shard k of n: by a hash of the id, so
    every job deals the same, and a file's slow tests are spread over the jobs."""
    return int(hashlib.sha256(nodeid.encode()).hexdigest(), 16) % n == k - 1


def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    """Loaded as a pytest plugin (`-p select_tests`) with SHARD_ENV set to K/N: keeps the
    collected tests of shard K of N and reports the others deselected."""
    k, _, n = os.environ.get(SHARD_ENV, "").partition("/")
    if not (k.isdigit() and n.isdigit() and 1 <= int(k) <= int(n)):
        raise ValueError(f"{SHARD_ENV} must be K/N, not {os.environ.get(SHARD_ENV)!r}")
    kept = [item for item in items if in_shard(item.nodeid, int(k), int(n))]
    dropped = [item for item in items if not in_shard(item.nodeid, int(k), int(n))]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept


def summary(selection: Mapping[str, object]) -> dict[str, object]:
    count = shard_count(list(selection["tests"]))  # type: ignore[call-overload]
    return {**selection, "count": count, "shards": list(range(1, count + 1))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("base")
    parser.add_argument("head", nargs="?", default="HEAD")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--summary", action="store_true")
    what.add_argument("--shard", metavar="K/N")
    args = parser.parse_args(argv)
    selection = select(changed_files(args.base, args.head), ROOT, tracked_files())
    if args.summary:
        print(json.dumps(summary(selection)))
        return 0
    k, _, n = str(args.shard).partition("/")
    tests = list(selection["tests"])  # type: ignore[call-overload]
    count = shard_count(tests)
    if not (k.isdigit() and n.isdigit() and int(n) == count and 1 <= int(k) <= int(n)):
        print(f"--shard {args.shard}: the selection has {count} shards", file=sys.stderr)
        return 2
    print("\n".join(tests))
    return 0


if __name__ == "__main__":
    sys.exit(main())
