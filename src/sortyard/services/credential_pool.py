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

from sortyard.credential_precedence import (
    PERSONAL,
    WORKSPACE,
    foreign_slots,
    get_credential,
    lock_for_read,
)
from sortyard.secrets import CredentialStore
from sortyard.secrets.capacity import EXHAUST, Connect, marker_of, out_of_capacity
from sortyard.secrets.kubernetes import SEAL_FILE
from sortyard.secrets.slots import DEFAULT, RETIRED, data_key, keys_of, secret_name
from sortyard.secrets.store import RetiredCredential


class StoreCredentialPool:
    """``workspace`` is the workspace the store's credentials belong to
    (SORTYARD_CREDENTIAL_WORKSPACE): a Job of another workspace never runs on any of them,
    and a Job never runs on a credential the registry holds as personal or as another
    workspace's (with none configured: on no registered one). The store is read and the
    registry filtered under the registry's lock (`credential_precedence.lock_for_read`), so no
    write changes whose a listed value is in between.

    A Job holds its credential by Secret name and key, which its pod resolves when it starts,
    after the shared credential it was chosen on may have been removed and another (a personal
    one, or another workspace's on a reassigned store) written at that name. So each credential
    offered carries its write's `seal` (`secrets.kubernetes.SEALED`; a write made before writes
    were sealed is sealed first, `seal`), and the Job runs only on that write
    (sortyard.services.worker). One that cannot be sealed is not offered. A store with no seals
    at all (no `seal`) offers its credentials as they are listed."""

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
            # Each on its write's seal: a Job runs on the write it was chosen on, or not at all.
            sealed = {n: self._sealed(f"{kind}/{n}", e) for n, e in found.items()}
            found = {n: e for n, e in sealed.items() if e is not None}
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
        cannot be sealed, it holds only a retired file, or the Job is of another workspace.

        The slot is the run's credential only while the registry still holds it as what the
        run resolved to: ``workspace``'s, of the run's recorded scope (``run``'s
        `credential_scope`), and, when personal, its principal's (`principal_id`); not pending
        nor revoked. A slot removed and registered again since (another workspace's, on a
        reassigned store, or another person's) is not offered. That check, the store's read
        and the write's seal are made under the registry's lock (`lock_for_read`), so no write
        lands between them: the Job runs on the write the run's owner holds, or on none."""
        if workspace is not None and self._workspace is not None and workspace != self._workspace:
            return None, None
        kind, _, name = slot.rpartition("/")
        with self._connect() as conn, conn.transaction():
            lock_for_read(conn)
            if not self._owned(conn, slot, workspace, run or {}):
                return None, None
            entry: Mapping[str, Any] | None = self._stored([kind]).get(kind, {}).get(name)
            if entry is not None:
                entry = self._sealed(slot, entry)
        if entry is None or (kind in RETIRED and self._retired(slot)):
            return None, None
        out = out_of_capacity(self._connect, {slot: entry}, self._clock())
        if slot in out:
            return None, out[slot].isoformat()
        return _offer(kind, name, entry), None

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

    def _sealed(self, slot: str, entry: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """``entry`` with its write's seal; a write made before writes were sealed is sealed
        first. None when it cannot be (removed, or written again in between: the next look
        tries again). A store with no seals answers ``entry`` as it is."""
        seal = getattr(self._store, "seal", None)
        if entry.get("seal") or seal is None:
            return entry
        # The listed write alone: a write since (another credential's, maybe) is not sealed
        # here for this entry.
        made = seal(slot, entry.get("generation") or None)
        return None if made is None else {**entry, "generation": made, "seal": made}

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


def _offer(kind: str, name: str, entry: Mapping[str, Any]) -> Mapping[str, str]:
    """How a Job is given the credential ``name`` of ``kind``: its Secret and key, its file,
    its write's marker and seal. Never a value."""
    (file,) = keys_of(kind)
    return {
        "slot": f"{kind}/{name}",
        "secret": secret_name(kind),
        "key": data_key(name, file),
        "file": file,
        "marker": marker_of(entry),
        # The scope captured at selection: every credential offered is the workspace's shared
        # one (personal and foreign ones are left out). A Job's use is recorded with it, never
        # the slot's scope at use.
        "scope": WORKSPACE,
        **(
            {"seal": str(entry["seal"]), "seal_key": data_key(name, SEAL_FILE)}
            if entry.get("seal")
            else {}
        ),
    }
