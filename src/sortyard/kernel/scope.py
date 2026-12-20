"""An item's scope: the repositories, and optionally the paths, it may change (plan item X1,
P10; DECISIONS.md SY-DEC-040). Given at admission (`scope`, amendable since D1), it defaults to
the item's own repository. A review finding anchored outside it is noticed, not worked: it does
not block the merge and never reaches the fixer. Whether a finding is outside is judged here, in
Sortyard's code, from the anchor the reviewer reports (`repository`, `file`), never by the
reviewer (SY-DEC-036 rule 8)."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Mapping, Sequence
from typing import Any

KEYS = ("repositories", "paths")
# A repository anchor as GitHub names one (owner/name); an anchor of any other shape, or a file
# anchor longer than a path can be or leaving the repository, is not placed: inside.
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
FILE_LIMIT = 4096


def default(repository: str) -> dict[str, Any]:
    """The scope of an item that names none: its own repository, every path."""
    return {"repositories": [repository]}


def reasons(scope: Any, repositories: Sequence[str] | None = None) -> list[str]:
    """Every reason `scope` is not one an item can have; `repositories`, when given, are the
    lane's, and a scope may name no other."""
    if not isinstance(scope, Mapping):
        return ["bad-scope: the scope is not an object of repositories and paths"]
    found: list[str] = []
    if unknown := sorted(set(scope) - set(KEYS)):
        found.append(f"bad-scope: unknown keys {unknown} (known: {list(KEYS)})")
    named = scope.get("repositories")
    if not isinstance(named, list) or not named or not all(_text(r) for r in named):
        found.append("bad-scope: repositories must be a non-empty list of repository names")
    elif repositories is not None:
        found += [
            f"scope-outside-lane: the scope names repository {r!r}, which the lane does not "
            f"declare (its repositories: {sorted(repositories)})"
            for r in named
            if r not in repositories
        ]
    paths = scope.get("paths")
    if paths is not None and (not isinstance(paths, list) or not all(map(_text, paths))):
        found.append("bad-scope: paths must be a list of paths or glob patterns")
    return found


def of(scope: Any, repository: str) -> dict[str, Any]:
    """The scope an item works in: `scope` as stored when it is one, else its repository's."""
    return dict(scope) if not reasons(scope) else default(repository)


# The finding kinds no scope sets aside: they block wherever they are anchored.
NEVER_OUTSIDE = frozenset({"security", "data-loss"})


def inside(scope: Mapping[str, Any], repository: str, finding: Any) -> bool:
    """Whether a finding is anchored inside `scope`. Its anchor is the `repository` and `file`
    the reviewer reported; with no repository (or one not shaped owner/name) it is the item's
    (`repository`), with no file it is the repository as a whole. One it cannot place is
    inside: it is worked as before, so a garbled anchor never takes a blocking finding out. A
    security or data-loss finding is inside wherever it is anchored (audit of 2026-12-07, S3): no
    scope sets it aside, in the worker's packing or in the lane's split."""
    if not isinstance(finding, Mapping):
        return True
    kind = finding.get("kind")
    if isinstance(kind, str) and kind in NEVER_OUTSIDE:
        return True
    named = finding.get("repository")
    named = named.strip() if isinstance(named, str) else ""
    where = named if REPOSITORY_NAME.fullmatch(named) else repository
    if where not in list(scope.get("repositories") or [repository]):
        return False
    paths, file = scope.get("paths"), finding.get("file")
    if not paths or not isinstance(file, str) or not file.strip():
        return True
    path = file.strip().removeprefix("./")
    if len(path) > FILE_LIMIT or path.startswith("/") or ".." in path.split("/"):
        return True  # an anchor it cannot place in the repository: worked as before
    return any(_matches(path, str(p).strip().strip("/")) for p in paths)


def path_listed(scope: Mapping[str, Any], path: str) -> bool:
    """Whether a changed `path` is one the item's `scope` lists (every path is, when the scope
    lists no paths): what a fix's diff touches outside it is scope growth
    (sy-scope-growth-record-not-hold, CASE 1)."""
    paths = scope.get("paths") if isinstance(scope, Mapping) else None
    if not paths:
        return True
    path = path.strip().removeprefix("./")
    return any(_matches(path, str(p).strip().strip("/")) for p in paths)


def split(
    scope: Mapping[str, Any], repository: str, findings: Sequence[Any]
) -> tuple[list[Any], list[Any]]:
    """`findings` as (inside the scope, outside it), each in its order. A security or data-loss
    finding is never outside (`inside`): it blocks wherever it is anchored."""
    kept: list[Any] = []
    outside: list[Any] = []
    for finding in findings:
        (kept if inside(scope, repository, finding) else outside).append(finding)
    return kept, outside


def said(scope: Mapping[str, Any]) -> str:
    """The scope in the words a brief gives it."""
    text = "This item may change only repositories " + ", ".join(map(str, scope["repositories"]))
    if scope.get("paths"):
        text += ", and in them only the paths " + ", ".join(map(str, scope["paths"]))
    return text + "."


def _matches(path: str, pattern: str) -> bool:
    return (
        not pattern
        or path == pattern
        or path.startswith(pattern + "/")
        or fnmatch.fnmatchcase(path, pattern)
    )


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())
