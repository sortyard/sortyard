"""One monotonic revision per credential slot, in the database (R3; migration 0030).

Every write of a slot's value goes through `write` here: storing a value (the credential API,
a personal credential), a sign-in's store (Codex from the API's poll, Claude from the kernel
service), a refresh and a removal. `write` is a compare-and-set, in the caller's transaction,
on the slot's row (`sortyard.credential_slot`, locked FOR UPDATE):

- the writer's revision must be the row's: a writer that holds one (a sign-in, given its
  revision once at launch by `issue`; a refresh carrying the revision it read) gives it, and is
  refused when it is not the current one, whenever its write lands; a person's own write from
  the API reads it here, under the row's lock, in the transaction that writes;
- the row's workspace, when it has one, must be the writer's: another workspace's write is
  refused at write time, whatever creation times or listings say;
- the row's revision then moves up by one, before the store is written, in the same
  transaction: a failed store write rolls the bump back, and no two writes of a slot cross,
  since every one holds the row's lock while it writes.

A removal (`delete=True`) bumps the revision too and leaves the row as a tombstone (`deleted`,
no workspace): it is never deleted, and its revision never goes down (a trigger refuses
both), so no earlier revision is ever current again. A sign-in after the removal is issued a
new revision and may store.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

T = TypeVar("T")

Conn = Any

STALE = (
    "credential {slot!r} was written or removed since this writer was given revision"
    " {held}: this write is refused (the slot is at revision {current})"
)
FOREIGN = "credential {slot!r} is held by another workspace: this write is refused"


class Refused(Exception):
    """A write whose revision is not the slot's current one, or whose workspace does not hold
    the slot. `code`: `stale_revision` or `foreign_slot`."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Slot:
    slot: str
    revision: int
    workspace_id: str | None
    deleted: bool


def current(conn: Conn, slot: str) -> Slot | None:
    """The slot's row as it is now, unlocked; None for a slot never written through here."""
    row = conn.execute(
        "SELECT slot, revision, workspace_id, deleted FROM sortyard.credential_slot"
        " WHERE slot = %s",
        [slot],
    ).fetchone()
    return Slot(*row) if row else None


def _locked(conn: Conn, slot: str) -> Slot:
    # A slot never written through here starts at revision 1, held by nobody (a value stored
    # before migration 0030, or none at all).
    conn.execute(
        "INSERT INTO sortyard.credential_slot (slot, revision, workspace_id, deleted)"
        " VALUES (%s, 1, NULL, false) ON CONFLICT (slot) DO NOTHING",
        [slot],
    )
    row = conn.execute(
        "SELECT slot, revision, workspace_id, deleted FROM sortyard.credential_slot"
        " WHERE slot = %s FOR UPDATE",
        [slot],
    ).fetchone()
    return Slot(*row)


def _check_owner(found: Slot, workspace_id: str) -> None:
    if found.workspace_id is not None and found.workspace_id != workspace_id:
        raise Refused(FOREIGN.format(slot=found.slot), "foreign_slot")


def _bump(conn: Conn, found: Slot, workspace_id: str | None, deleted: bool) -> int:
    row = conn.execute(
        "UPDATE sortyard.credential_slot SET revision = revision + 1, workspace_id = %s,"
        " deleted = %s, updated_at = now() WHERE slot = %s AND revision = %s RETURNING revision",
        [workspace_id, deleted, found.slot, found.revision],
    ).fetchone()
    if row is None:  # never: the row is locked; kept as the compare-and-set's own check
        raise Refused(
            STALE.format(slot=found.slot, held=found.revision, current="?"), "stale_revision"
        )
    return int(row[0])


def issue(conn: Conn, slot: str, workspace_id: str) -> int:
    """Give a sign-in of ``workspace_id`` its revision of ``slot``, once, at its launch: the
    slot's revision moves up by one and is the sign-in's from now on; the slot is held by the
    workspace (Refused when another holds it). Any write after this one (a removal, a rotation,
    another sign-in's issue) moves it again, and the sign-in's store is refused."""
    found = _locked(conn, slot)
    _check_owner(found, workspace_id)
    return _bump(conn, found, workspace_id, found.deleted)


def write(
    conn: Conn,
    slot: str,
    workspace_id: str,
    held: int | None,
    store_write: Callable[[], T],
    *,
    delete: bool = False,
) -> tuple[T, int]:
    """Write ``slot`` by ``store_write`` as a compare-and-set against ``held`` (None: the
    writer's revision is the one read here, under the lock), in ``conn``'s transaction: the
    answer of the store write and the slot's new revision. Refused (nothing written) when
    ``held`` is not the slot's revision or another workspace holds the slot. ``delete``: a
    removal, which leaves a tombstone."""
    found = _locked(conn, slot)
    if held is not None and held != found.revision:
        raise Refused(STALE.format(slot=slot, held=held, current=found.revision), "stale_revision")
    _check_owner(found, workspace_id)
    new = _bump(conn, found, None if delete else workspace_id, delete)
    return store_write(), new
