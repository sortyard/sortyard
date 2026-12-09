"""Fences for tests that write the credential store directly (R3: every store write carries
the `sortyard.secrets.revision.Fence` its compare-and-set gave it)."""

from __future__ import annotations

import itertools
from typing import Any

try:
    from sortyard.secrets.revision import Fence
except ImportError:  # a commit before the store's writes were fenced (run against the base)
    from collections import namedtuple

    Fence: Any = namedtuple("Fence", "slot revision")  # type: ignore[no-redef]

_next = itertools.count(1)


def seed(slot: str) -> Fence:
    """A value planted before any write through the API: revision 1, the one a slot's row
    starts at, so the first fenced write after it (revision 2) is later."""
    return Fence(slot, 1)


def rising(slot: str) -> Fence:
    """Each call a later revision: for tests of the store alone, write after write."""
    return Fence(slot, next(_next))


def plant(store: Any, slot: str, files: dict[str, bytes], revision: str | None = None) -> Any:
    """A value planted in ``store`` before any write through the API (`seed`'s fence), on a
    store whose writes take a fence; on one from before (the base, for the I123 check) as it
    was written then."""
    import inspect

    if "fence" in inspect.signature(store.put).parameters:
        return store.put(slot, files, revision, fence=seed(slot))
    return store.put(slot, files, revision)
