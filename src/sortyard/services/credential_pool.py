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

A slot is read through its pointer in the database (R3, `sortyard.secrets.revision.Slots`):
each credential offered names the very value object it was chosen on (`ref`), which is never
modified; the launcher copies that value into the Job's own Secret, so a Job runs on the value
it was chosen on, or (the object collected meanwhile) on none.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from sortyard.credential_precedence import (
    PERSONAL,
    WORKSPACE,
    foreign_slots,
    get_credential,
    lock_for_read,
)
from sortyard.secrets.capacity import EXHAUST, Connect, marker_of, out_of_capacity
from sortyard.secrets.revision import Slots as CredentialStore
from sortyard.secrets.slots import DEFAULT, RETIRED, keys_of
from sortyard.secrets.store import RetiredCredential


class StoreCredentialPool:
    """``workspace`` is the workspace the store's credentials belong to
    (SORTYARD_CREDENTIAL_WORKSPACE): a Job of another workspace never runs on any of them,
    and a Job never runs on a credential the registry holds as personal or as another
    workspace's (with none configured: on no registered one). The store is read and the
    registry filtered under the registry's lock (`credential_precedence.lock_for_read`), so no
    write changes whose a listed value is in between.

    Each credential offered names the value object its slot pointed at when listed (`ref`):
    the launcher copies that value, never one written at the slot since."""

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

    def fetch(self, ref: str) -> Mapping[str, bytes]:
        """The files of the value object ``ref`` a credential offered named (kernel-side: the
        launcher copies them into the Job's own Secret)."""
        return self._store.store.fetch(ref)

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
                slots = {
                    f"{kind}/{name}": entry
                    for kind, found in stored.items()
                    for name, entry in found.items()
                }
                foreign = foreign_slots(conn, self._workspace, slots)
        for kind, found in stored.items():  # the kinds' order, then `default`, then by name
            # A personal credential is used only on its owner's behalf (SY-DEC-028 (3).6): a
            # Job this pool launches is bound to no principal, so it never runs on one; nor on
            # another workspace's.
            found = {n: e for n, e in found.items() if f"{kind}/{n}" not in foreign}
            if kind in RETIRED:  # one with only the earlier format's file must sign in again
                found = {n: e for n, e in found.items() if not self._retired(f"{kind}/{n}")}
            for name in sorted(found, key=lambda n: (n != DEFAULT, n)):
                order.append((kind, name))
                listed[f"{kind}/{name}"] = found[name]
        out = out_of_capacity(self._connect, listed, self._clock())
        usable = [
            _offer(kind, name, listed[f"{kind}/{name}"])
            for kind, name in order
            if f"{kind}/{name}" not in out
        ]
        again = min(out.values()).isoformat() if out and not usable else None
        return usable, again

    def credential(
        self, slot: str, workspace: str | None = None, run: Mapping[str, Any] | None = None
    ) -> tuple[Mapping[str, str] | None, str | None]:
        """The one credential at ``slot`` for a Job of ``workspace``, as `usable` offers one:
        the credential a stage run resolved to (`sortyard.credential_precedence`), whatever
        its scope, since the resolution decided the run may use it. (None, the time it is back)
        when it is out of capacity; (None, None) when the store holds none there, its write
        holds only a retired file, or the Job is of another workspace.

        The slot is the run's credential only while the registry still holds it as what the
        run resolved to: ``workspace``'s, of the run's recorded scope (``run``'s
        `credential_scope`), and, when personal, its principal's (`principal_id`); not pending
        nor revoked. A slot removed and registered again since (another workspace's, on a
        reassigned store, or another person's) is not offered. That check, the store's read
        are made under the registry's lock (`lock_for_read`), so no write
        lands between them: the Job runs on the write the run's owner holds, or on none."""
        if workspace is not None and self._workspace is not None and workspace != self._workspace:
            return None, None
        kind, _, name = slot.rpartition("/")
        with self._connect() as conn, conn.transaction():
            lock_for_read(conn)
            if not self._owned(conn, slot, workspace, run or {}):
                return None, None
            held = get_credential(conn, slot)
            scope = held.scope if held is not None else WORKSPACE
            entry: Mapping[str, Any] | None = self._stored([kind]).get(kind, {}).get(name)
        if entry is None or (kind in RETIRED and self._retired(slot)):
            return None, None
        out = out_of_capacity(self._connect, {slot: entry}, self._clock())
        if slot in out:
            return None, out[slot].isoformat()
        return _offer(kind, name, entry, scope), None

    def _owned(self, conn: Any, slot: str, workspace: str | None, run: Mapping[str, Any]) -> bool:
        """Whether the registry holds ``slot`` now as the credential ``run`` resolved to."""
        found = get_credential(conn, slot)
        owner = workspace if workspace is not None else self._workspace
        if found is None or found.pending or found.revoked_at is not None:
            return False
        if owner is None or found.workspace_id != owner:
            return False
        scope = run.get("credential_scope")
        if scope is not None and found.scope != scope:
            return False
        if found.scope == PERSONAL:
            return found.owner_id is not None and found.owner_id == run.get("principal_id")
        # A shared credential is the credential workspace's: the store's values are its alone.
        return found.scope == WORKSPACE and found.workspace_id == self._workspace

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


def _offer(
    kind: str, name: str, entry: Mapping[str, Any], scope: str = WORKSPACE
) -> Mapping[str, str]:
    """How a Job is given the credential ``name`` of ``kind``: the value object its slot points
    at (`ref`, copied into the Job's own Secret at launch), its file, its write's marker, and
    its scope as the registry held it at selection (a run's resolved credential may be its
    principal's personal one, R1). Never a value."""
    (file,) = keys_of(kind)
    return {
        "slot": f"{kind}/{name}",
        "ref": str(entry["generation"]),
        # The slot's revision when the value was chosen (R3): given to the Job once, at launch,
        # with the value it runs on, and kept on its record (a launch retry keeps it).
        "revision": str(entry.get("slot_revision", "")),
        "file": file,
        "marker": marker_of(entry),
        # The scope captured at selection: the pool offers the workspace's shared ones alone
        # (personal and foreign ones are left out); a run's resolved credential is offered
        # with the scope the registry holds it at. A Job's use is recorded with it, never the
        # slot's scope at use.
        "scope": scope,
    }
