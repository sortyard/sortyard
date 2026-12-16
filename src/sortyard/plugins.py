"""One loader for entry-point adapters (SY-DEC-042 Build entry 1).

An adapter is a Python entry point of a group (`sortyard.credential_stores`,
`sortyard.auth_providers`, ...), selected by name. `load` returns the object an entry point
names, without calling it; `load_all` does the same for a list of names, in order, and loads
none when any is missing. A missing name raises `PluginError`, whose text names the group, the
name and the installed names; a caller with its own error class catches it and raises that.
An installed entry point that fails while loading raises `PluginLoadError` (never a
`PluginError`, even when the failure is a `PluginError` of the adapter's own lookups), so a
caller that treats `PluginError` as "not installed" never reports an installed adapter missing.
"""

from __future__ import annotations

from collections.abc import Sequence
from importlib import metadata


class PluginError(LookupError):
    """No entry point of `group` is called `name`; `known` are the installed names."""

    def __init__(self, group: str, name: str, known: Sequence[str]) -> None:
        self.group = group
        self.name = name
        self.known = tuple(sorted(set(known)))
        super().__init__(
            f"no entry point {name!r} in group {group}; "
            f"installed: {', '.join(self.known) or '(none)'}"
        )


class PluginLoadError(RuntimeError):
    """The entry point `name` of `group` is installed, but loading it raised a `PluginError`
    (a lookup the adapter makes while it is imported); that error is the `__cause__`."""

    def __init__(self, group: str, name: str, cause: PluginError) -> None:
        self.group = group
        self.name = name
        super().__init__(f"entry point {name!r} in group {group} failed to load: {cause}")


def _load(group: str, point: metadata.EntryPoint) -> object:
    """The object `point` names; a `PluginError` while loading it is not a miss of `point`."""
    try:
        return point.load()
    except PluginError as failure:
        raise PluginLoadError(group, point.name, failure) from failure


def _points(group: str) -> dict[str, metadata.EntryPoint]:
    """The group's entry points by name; the first of a repeated name wins."""
    points: dict[str, metadata.EntryPoint] = {}
    for point in metadata.entry_points(group=group):
        points.setdefault(point.name, point)
    return points


def names(group: str) -> list[str]:
    """The names of the group's installed entry points, sorted."""
    return sorted(_points(group))


def load(group: str, name: str, *, builtin: object | None = None) -> object:
    """The object the entry point `name` of `group` names, not called.

    `builtin`, when given, is the package's own default for `name` before its entry point is
    installed: it is returned as it is (never called) when no entry point has that name.
    """
    points = _points(group)
    if name in points:
        return _load(group, points[name])
    if builtin is not None:
        return builtin
    raise PluginError(group, name, list(points))


def load_all(group: str, names: Sequence[str]) -> list[object]:
    """The objects the entry points `names` of `group` name, in that order, none called.
    Every name is checked before any is loaded: a missing one loads none."""
    points = _points(group)
    for name in names:
        if name not in points:
            raise PluginError(group, name, list(points))
    return [_load(group, points[name]) for name in names]
