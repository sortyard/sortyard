"""Fences for tests that write the credential store directly (R3: every store write carries
the `sortyard.secrets.revision.Fence` its compare-and-set gave it)."""

from __future__ import annotations

import itertools

from sortyard.secrets.revision import Fence

_next = itertools.count(1)


def seed(slot: str) -> Fence:
    """A value planted before any write through the API: revision 1, the one a slot's row
    starts at, so the first fenced write after it (revision 2) is later."""
    return Fence(slot, 1)


def rising(slot: str) -> Fence:
    """Each call a later revision: for tests of the store alone, write after write."""
    return Fence(slot, next(_next))
