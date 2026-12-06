"""The stored credentials worker Jobs run on, and which are out of capacity (SY-DEC-031).

`StoreCredentialPool` is the kernel's `CredentialPool` (sortyard.lane.worker): the credentials
come from the credential store (metadata only: names, write stamps, never a value), and which
are out of capacity from `sortyard.credential_capacity` (migration 0014). A credential is out of
capacity while its row's `until` is ahead and the row is for its current write (`marker`, the
store's updated_at and revision): a rotation or a removal ends the mark.

A credential that holds only files of its kind's earlier format (`slots.RETIRED`: a byos/claude
`.credentials.json` written before the token) is never chosen: a Job on it would run without
the current file and fail for a reason that is not capacity. When every stored credential of the
kinds is such, the choice is as if none is stored, not every one out of capacity.

Only the kubernetes store can be read by a Job (its Secrets are referenced by `secretKeyRef`), so
the kernel builds this pool with that store alone; with any other store Jobs keep their lane
secrets.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from sortyard.credential_precedence import foreign_slots, lock_for_read
from sortyard.secrets import CredentialStore
from sortyard.secrets.capacity import EXHAUST, Connect, marker_of, out_of_capacity
from sortyard.secrets.slots import DEFAULT, RETIRED, data_key, is_reserved, keys_of, secret_name
from sortyard.secrets.store import RetiredCredential


class StoreCredentialPool:
    """``workspace`` is the workspace the store's credentials belong to
    (SORTYARD_CREDENTIAL_WORKSPACE): a Job of another workspace never runs on any of them,
    and a Job never runs on a credential the registry holds as personal or as another
    workspace's (with none configured: on no registered one), nor on one stored under a name of
    a personal credential's shape (`slots.is_reserved`), whoever's the registry says it is: a
    Job holds its credential by Secret name and key, which its pod resolves when it starts, and
    a personal credential may take such a name once the shared one stored there is removed, so
    a Job only ever refers to a name no personal value can come to be stored at. The store is
    read and the registry filtered under the registry's lock
    (`credential_precedence.lock_for_read`), so no write changes whose a listed value is in
    between."""

    def __init__(
        self,
        store: CredentialStore,
        connect: Connect,
        clock: Callable[[], float] = time.time,
        workspace: str | None = None,
    ) -> None:
        self._store, self._connect, self._clock = store, connect, clock
        self._workspace = workspace

    @property
    def store(self) -> CredentialStore:
        return self._store

    def usable(
        self, kinds: Sequence[str], workspace: str | None = None
    ) -> tuple[list[Mapping[str, str]], str | None]:
        if workspace is not None and self._workspace is not None and workspace != self._workspace:
            return [], None  # the store's credentials are the credential workspace's alone
        listed: dict[str, Mapping[str, Any]] = {}
        order: list[tuple[str, str]] = []
        stored = self._stored(kinds)
        foreign: frozenset[str] = frozenset()
        if any(stored.values()):  # the registry says whose each is, not a name's shape
            with self._connect() as conn, conn.transaction():
                lock_for_read(conn)  # read again under the lock: no write lands in between
                stored = self._stored(kinds)
                foreign = foreign_slots(conn, self._workspace)
        for kind, found in stored.items():  # the kinds' order, then `default`, then by name
            # A personal credential is used only on its owner's behalf (SY-DEC-028 (3).6): a
            # Job this pool launches is bound to no principal, so it never runs on one; nor on
            # another workspace's.
            found = {n: e for n, e in found.items() if f"{kind}/{n}" not in foreign}
            # Nor on one under a personal name's shape (a legacy shared one): the Job's Secret
            # reference would reach whatever personal value is stored there after its removal.
            found = {n: e for n, e in found.items() if not is_reserved(n)}
            if kind in RETIRED:  # one with only the earlier format's file must sign in again
                found = {n: e for n, e in found.items() if not self._retired(f"{kind}/{n}")}
            for name in sorted(found, key=lambda n: (n != DEFAULT, n)):
                order.append((kind, name))
                listed[f"{kind}/{name}"] = found[name]
        out = out_of_capacity(self._connect, listed, self._clock())
        usable: list[Mapping[str, str]] = []
        for kind, name in order:
            slot = f"{kind}/{name}"
            if slot in out:
                continue
            (file,) = keys_of(kind)
            usable.append(
                {
                    "slot": slot,
                    "secret": secret_name(kind),
                    "key": data_key(name, file),
                    "file": file,
                    "marker": marker_of(listed[slot]),
                }
            )
        again = min(out.values()).isoformat() if out and not usable else None
        return usable, again

    def _stored(self, kinds: Sequence[str]) -> dict[str, dict[str, Mapping[str, Any]]]:
        return {
            kind: {entry["name"]: entry for entry in self._store.list(kind) if entry.get("set")}
            for kind in dict.fromkeys(kinds)
        }

    def _retired(self, slot: str) -> bool:
        """Whether the store says `slot` holds only files of its kind's earlier format. The
        value read is dropped at once. Any other failure of the read is raised, as a failure of
        the store's list is: a credential the read could not tell is never chosen."""
        try:
            self._store.read(slot)
        except RetiredCredential:
            return True
        return False

    def exhaust(self, slot: str, marker: str, until: str) -> None:
        # A late result of a write that is gone (rotated or removed since the Job started) marks
        # nothing: the current write's own mark, if any, stays.
        if marker != marker_of(self._store.describe(slot)):
            return
        with self._connect() as conn:
            conn.execute(EXHAUST, [slot, marker, datetime.fromisoformat(until)])
