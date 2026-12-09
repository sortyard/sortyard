"""Planting credentials for tests (R3: a value is a slot's only by its pointer in the database).

Test setup plants a value as an earlier writer would have left it: a new value object in the
store, and the slot's row moved to it (revision up by one), without the checks a writer is
held to (`Planted`). Every write a test exercises goes through the product's own path
(`sortyard.secrets.revision.write`, the API, the sign-in launcher).
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Mapping
from typing import Any

from sortyard.secrets import revision
from sortyard.secrets.revision import Slots

_next = itertools.count(1)


def seed(slot: str) -> Any:
    """Kept for call sites written for fenced store writes: a planted write takes none."""
    return None


def rising(slot: str) -> Any:
    return None


class Planted(Slots):
    """`Slots` over ``store`` with test setup's `put` and `remove`: each plants (or removes) a
    value at the slot's next revision. ``workspace``: the workspace the slot is left held by
    (None: as it was)."""

    def __init__(
        self, store: Any, connect: Callable[[], Any], workspace: str | None = None
    ) -> None:
        super().__init__(store, connect)
        self.workspace = workspace

    def put(
        self,
        slot: str,
        files: Mapping[str, bytes],
        writer: str | None = None,
        *,
        fence: Any = None,
    ) -> dict[str, Any]:
        ref = revision.value_ref(slot)
        self.store.create(ref, slot, files)
        self._move(slot, ref, writer)
        return self.describe(slot)

    def remove(self, slot: str, *, fence: Any = None) -> None:
        self._move(slot, None, None)

    def _move(self, slot: str, ref: str | None, writer: str | None) -> None:
        assert self._connect is not None
        with self._connect() as conn, conn.transaction():
            found = revision._locked(conn, slot)
            if ref is not None:
                conn.execute(
                    "INSERT INTO sortyard.credential_value (ref, slot, state)"
                    " VALUES (%s, %s, 'live')",
                    [ref, slot],
                )
            if found.pointer is not None:
                conn.execute(
                    "UPDATE sortyard.credential_value SET state = 'superseded' WHERE ref = %s",
                    [found.pointer],
                )
            conn.execute(
                "UPDATE sortyard.credential_slot SET revision = revision + 1, pointer = %s,"
                " deleted = %s, writer = %s, legacy = false, updated_at = now(),"
                " workspace_id = COALESCE(%s, workspace_id) WHERE slot = %s",
                [ref, ref is None, writer, self.workspace, slot],
            )


def plant(store: Any, slot: str, files: dict[str, bytes], revision: str | None = None) -> Any:
    """A value planted in ``store`` (a `Planted`) before any write through the API."""
    return store.put(slot, files, revision)


class MemoryValues:
    """A strict in-memory `CredentialStore` (values only, each written once, never modified):
    for tests whose store is not the subject. ``objects``: ref -> files."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, bytes]] = {}
        self.created: list[str] = []

    def create(self, ref: str, slot: str, files: Mapping[str, bytes]) -> None:
        from sortyard.secrets.slots import keys_of, split

        kind, _ = split(slot)
        if set(files) != set(keys_of(kind)):
            raise ValueError(f"credential kind {kind!r} takes exactly the keys {keys_of(kind)}")
        if ref in self.objects:
            return  # a write retried under its own ref: the object stays as it was
        self.objects[ref] = dict(files)
        self.created.append(ref)

    def discard(self, ref: str) -> None:
        self.objects.pop(ref, None)

    def fetch(self, ref: str) -> dict[str, bytes]:
        from sortyard.secrets.store import CredentialStoreError

        if ref not in self.objects:
            raise CredentialStoreError(f"credential value {ref} is not there")
        return dict(self.objects[ref])


class Memory(Planted):
    """`Planted` over a `MemoryValues` (shared by every `Memory` given the same one), with what
    the old in-memory fakes answered: ``values`` (slot -> files of every set slot) and
    ``revisions`` (slot -> the writer that named itself)."""

    def __init__(self, connect: Callable[[], Any], values: MemoryValues | None = None) -> None:
        super().__init__(values if values is not None else MemoryValues(), connect)

    def _rows(self) -> list[Any]:
        from sortyard.secrets.slots import KINDS

        with self._reading() as conn:
            return [row for kind in KINDS for row in revision.rows(conn, kind)]

    @property
    def values(self) -> dict[str, dict[str, bytes]]:
        return {r.slot: self.store.fetch(r.pointer) for r in self._rows() if r.pointer}

    @property
    def revisions(self) -> dict[str, str]:
        return {r.slot: r.writer for r in self._rows() if r.pointer and r.writer}
