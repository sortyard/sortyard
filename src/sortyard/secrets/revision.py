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
- the row's revision then moves up by one, and that bump is committed before the store is
  written (given the database's connect callable): the store is not in the database's
  transaction, so a store write that took effect is never left under an earlier revision by a
  rollback. The value is then written in a transaction that holds the row's lock and finds it
  still at the revision just committed, so no two writes of a slot cross.

A Claude sign-in's start records the revision the slot was at when it was accepted (`observe`),
and its launch is issued a revision only while the slot is still at it (`issue`'s expected). A
slot's row is first made held by the workspace the registry says holds the value already there.

The new revision travels with the value: the store write is handed the write's `Fence` (the
slot and the revision this write takes it to), stamps it on the value it writes (the store's
`fence` of the slot) in the same request, and refuses a write whose fence is below the one the
value already carries (`CredentialStore.put`, `remove`). A reader that is to write back (a
keeper's refresh) reads the revision with the value, from the store (`credentials` listing's
`revision`), never from this table alone: between the bump's commit and the value's write the
table is ahead of the value, and a refresh that paired the old value with the new revision
would pass the compare-and-set and overwrite the value the write brings. Read with the value,
the old value carries the old revision, which the bump already made stale.

A write that names its writer (a sign-in's flow) and whose store write failed after its bump
committed (a transient store error) is finished by that writer's next attempt with the same
revision it held: the row still names it as the writer of the bump (`writer`) and is exactly
one past the revision it held, so nothing else wrote or removed the slot since (any other
write, issue or removal moves the revision and clears the writer). It is the same write
finished, not a new revision taken: no other holder of any revision gains anything by it.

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
    writer: str | None = None
    writing: bool = False
    value_revision: int = 0


@dataclass(frozen=True)
class Fence:
    """What a store write of a slot carries (`CredentialStore.put`, `remove`): the slot and the
    revision its compare-and-set took it to. Made only by `write`; the store stamps it on the
    value and refuses it when the value there already carries a later one."""

    slot: str
    revision: int


_COLUMNS = "slot, revision, workspace_id, deleted, writer, writing, value_revision"


def current(conn: Conn, slot: str) -> Slot | None:
    """The slot's row as it is now, unlocked; None for a slot never written through here."""
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.credential_slot WHERE slot = %s",
        [slot],
    ).fetchone()
    return Slot(*row) if row else None


def _locked(conn: Conn, slot: str) -> Slot:
    # A slot never written through here starts at revision 1, held by the workspace the
    # registry (`sortyard.model_credential`, one row per slot) says the value already there is
    # (a value stored before migration 0030): never unowned while a workspace holds it, so
    # another workspace's sign-in queued under an earlier release cannot claim it. With no
    # registry row it is held by nobody.
    conn.execute(
        "INSERT INTO sortyard.credential_slot (slot, revision, workspace_id, deleted)"
        " VALUES (%s, 1, (SELECT workspace_id FROM sortyard.model_credential WHERE slot = %s),"
        " false) ON CONFLICT (slot) DO NOTHING",
        [slot, slot],
    )
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.credential_slot WHERE slot = %s FOR UPDATE",
        [slot],
    ).fetchone()
    return Slot(*row)


def observe(conn: Conn, slot: str) -> int:
    """The slot's revision as it is now (its row made first, owner seeded: `_locked`), in
    ``conn``'s transaction: what a sign-in's start is accepted against. Its launch is issued a
    revision only while the slot is still at this one (`issue`'s ``expected``)."""
    return _locked(conn, slot).revision


def _check_owner(found: Slot, workspace_id: str) -> None:
    if found.workspace_id is not None and found.workspace_id != workspace_id:
        raise Refused(FOREIGN.format(slot=found.slot), "foreign_slot")


def _bump(
    conn: Conn,
    found: Slot,
    workspace_id: str | None,
    deleted: bool,
    writer: str | None = None,
    writing: bool = False,
) -> int:
    row = conn.execute(
        "UPDATE sortyard.credential_slot SET revision = revision + 1, workspace_id = %s,"
        " deleted = %s, writer = %s, writing = %s, updated_at = now()"
        " WHERE slot = %s AND revision = %s RETURNING revision",
        [workspace_id, deleted, writer, writing, found.slot, found.revision],
    ).fetchone()
    if row is None:  # never: the row is locked; kept as the compare-and-set's own check
        raise Refused(
            STALE.format(slot=found.slot, held=found.revision, current="?"), "stale_revision"
        )
    return int(row[0])


def issue(conn: Conn, slot: str, workspace_id: str, expected: int | None = None) -> int:
    """Give a sign-in of ``workspace_id`` its revision of ``slot``, once, at its launch: the
    slot's revision moves up by one and is the sign-in's from now on; the slot is held by the
    workspace (Refused when another holds it). Any write after this one (a removal, a rotation,
    another sign-in's issue) moves it again, and the sign-in's store is refused.

    ``expected``: the revision the slot was at when the sign-in was accepted (`observe`, at its
    start); the issue is refused unless the slot is still at it, so a start accepted before a
    removal, a rotation or another workspace's write is never given a revision after it."""
    found = _locked(conn, slot)
    if expected is not None and expected != found.revision:
        raise Refused(
            STALE.format(slot=slot, held=expected, current=found.revision), "stale_revision"
        )
    _check_owner(found, workspace_id)
    return _bump(conn, found, workspace_id, found.deleted)


def write(
    conn: Conn | Callable[[], Any],
    slot: str,
    workspace_id: str,
    held: int | None,
    store_write: Callable[[Fence], T],
    *,
    delete: bool = False,
    writer: str | None = None,
) -> tuple[T, int]:
    """Write ``slot`` by ``store_write`` as a compare-and-set against ``held`` (None: the
    writer's revision is the one read here, under the lock): the answer of the store write and
    the slot's new revision. Refused (nothing written) when ``held`` is not the slot's revision
    or another workspace holds the slot. ``delete``: a removal, which leaves a tombstone.
    ``store_write`` gets the write's `Fence`, which the store stamps on the value it writes.

    The store (a Kubernetes Secret) is not in the database's transaction: a store write that
    took effect stays when a transaction around it rolls back. So the compare-and-set and its
    bump are committed before the value is written, on a connection of their own (``conn`` is
    the database's connect callable), and the value is written in a second transaction that
    holds the slot's row locked and finds it still at the revision the first committed (else
    Refused: another write came first). Whatever the caller's transaction does after, every
    holder of an earlier revision is refused from the moment the value can be there. A plain
    connection (tests, a caller with no connect) does both in its own transaction.

    ``writer`` (a sign-in's flow id) names the writer on the bump: when its store write failed
    after the bump committed, its next attempt with the same ``held`` finishes that write at
    the revision the bump took (`_resumes`) instead of being refused."""
    if not callable(conn) or hasattr(conn, "execute"):
        found = _locked(conn, slot)
        if _resumes(found, workspace_id, held, writer):
            answer = store_write(Fence(slot, found.revision))
            _settle(conn, slot, found.revision, landed=True)
            return answer, found.revision
        _check(found, slot, workspace_id, held)
        new = _bump(conn, found, None if delete else workspace_id, delete, writer)
        answer = store_write(Fence(slot, new))
        _settle(conn, slot, new, landed=True)
        return answer, new
    connect = conn
    with connect() as own, own.transaction():
        found = _locked(own, slot)
        if _resumes(found, workspace_id, held, writer):
            new = found.revision  # in flight again, until it lands or fails (`readable`)
            own.execute(
                "UPDATE sortyard.credential_slot SET writing = true WHERE slot = %s"
                " AND revision = %s",
                [slot, new],
            )
        else:
            _check(found, slot, workspace_id, held)
            new = _bump(own, found, None if delete else workspace_id, delete, writer, True)
    try:
        with connect() as own, own.transaction():
            now = _locked(own, slot)
            if now.revision != new:
                raise Refused(
                    STALE.format(slot=slot, held=new, current=now.revision), "stale_revision"
                )
            answer = store_write(Fence(slot, new))
            _settle(own, slot, new, landed=True)
            return answer, new
    except BaseException:
        # The store write failed (or was refused): nothing is in flight at ``new`` any more,
        # and what the store holds is what readers read (`settled`).
        with connect() as own, own.transaction():
            _settle(own, slot, new)
        raise


def _settle(conn: Conn, slot: str, new: int, landed: bool = False) -> None:
    """The write at ``new`` is no longer in flight (`writing`): its value landed (``landed``:
    the store now holds the value written at ``new``, `value_revision`), or never will."""
    conn.execute(
        "UPDATE sortyard.credential_slot SET writing = false,"
        " value_revision = CASE WHEN %s THEN revision ELSE value_revision END"
        " WHERE slot = %s AND revision = %s",
        [landed, slot, new],
    )


def readable(conn: Conn, slot: str, fence: int) -> int | None:
    """The revision a reader that is to write ``slot`` back (a keeper's refresh) holds, given
    the store's ``fence`` of the value it read, read with that value (0: written before writes
    were fenced). The value's own fence, which a later write has made stale, unless the value
    is the last one that landed (`value_revision`) and no write is in flight (`writing`): then
    the slot's revision (a write whose store write failed took the revision and left that
    value current). Never the table's revision for a value a write is replacing: between a
    bump's commit and its value's write the table is ahead of the value, and pairing the old
    value with the new revision would let its refresh overwrite the value the write brings.
    None when there is nothing to hold (never written through here, and no fence)."""
    found = current(conn, slot)
    if found is None:
        return fence or None
    if not found.writing and not found.deleted and fence == found.value_revision:
        return found.revision
    return fence or None


def _resumes(found: Slot, workspace_id: str, held: int | None, writer: str | None) -> bool:
    """Whether this is ``writer``'s own write, bumped and committed from ``held`` and not
    finished (its store write failed; it is retried with the same value): the row names it as
    the bump's writer, is exactly one past ``held``, is held by its workspace, is no tombstone,
    and the value of that revision has not landed (`value_revision`). Any other write since moved
    the revision and cleared the writer."""
    return (
        writer is not None
        and held is not None
        and found.writer == writer
        and found.revision == held + 1
        and found.workspace_id == workspace_id
        and not found.deleted
        and found.value_revision < found.revision  # its value never landed: once it has, no
        # writer resumes into that revision again (a later store of the same flow is refused)
    )


def _check(found: Slot, slot: str, workspace_id: str, held: int | None) -> None:
    if held is not None and held != found.revision:
        raise Refused(STALE.format(slot=slot, held=held, current=found.revision), "stale_revision")
    _check_owner(found, workspace_id)


def refresh(
    connect: Conn | Callable[[], Any],
    slot: str,
    workspace_id: str,
    held: int,
    store_write: Callable[[Fence], T],
) -> tuple[T, int]:
    """A keeper's refresh of ``slot``: the revision it read when the refresh began (``held``,
    required) and its workspace, compare-and-set at the write (`write`). Refused when anything
    wrote or removed the slot since, or another workspace holds it."""
    if not isinstance(held, int) or isinstance(held, bool) or held < 1:
        raise Refused(STALE.format(slot=slot, held=held, current="?"), "stale_revision")
    return write(connect, slot, workspace_id, held, store_write)
