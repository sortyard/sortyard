"""The stored credentials worker Jobs run on, and which are out of capacity (SY-DEC-031).

`StoreCredentialPool` is the kernel's `CredentialPool` (sortyard.lane.worker): the credentials
come from the credential store (metadata only: names, write stamps, never a value), and which
are out of capacity from `sortyard.credential_capacity` (migration 0014). A credential is out of
capacity while its row's `until` is ahead and the row is for its current write (`marker`, the
store's updated_at and revision): a rotation or a removal ends the mark.

Only the kubernetes store can be read by a Job (its Secrets are referenced by `secretKeyRef`), so
the kernel builds this pool with that store alone; with any other store Jobs keep their lane
secrets.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from sortyard.secrets import CredentialStore
from sortyard.secrets.capacity import EXHAUST, Connect, marker_of, out_of_capacity
from sortyard.secrets.slots import DEFAULT, data_key, keys_of, secret_name


class StoreCredentialPool:
    def __init__(
        self, store: CredentialStore, connect: Connect, clock: Callable[[], float] = time.time
    ) -> None:
        self._store, self._connect, self._clock = store, connect, clock

    def usable(self, kinds: Sequence[str]) -> tuple[list[Mapping[str, str]], str | None]:
        listed: dict[str, Mapping[str, Any]] = {}
        order: list[tuple[str, str]] = []
        for kind in dict.fromkeys(kinds):  # the kinds' order, then `default`, then by name
            found = {entry["name"]: entry for entry in self._store.list(kind) if entry.get("set")}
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

    def exhaust(self, slot: str, marker: str, until: str) -> None:
        # A late result of a write that is gone (rotated or removed since the Job started) marks
        # nothing: the current write's own mark, if any, stays.
        if marker != marker_of(self._store.describe(slot)):
            return
        with self._connect() as conn:
            conn.execute(EXHAUST, [slot, marker, datetime.fromisoformat(until)])
