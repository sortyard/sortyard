"""One monotonic revision per credential slot, and the slot's value by pointer (R3; migration
0032).

Every write of a slot goes through `write` here: storing a value (the credential API, a
personal credential), a sign-in's store (Codex from the API's poll, Claude from the kernel
service), a refresh, a removal, and the kernel's carrying over of a value the earlier release
stored (`adopt`). There is no other way to make a value a slot's.

A write that brings a value first writes it to the store as an object of its own, never
modified (`CredentialStore.create`), recorded beforehand in `sortyard.credential_value` so it
is never lost track of. Then ONE database transaction locks the slot's row
(`sortyard.credential_slot`, FOR UPDATE) and:

- refuses unless the writer's revision is the row's (`held`): a writer that holds one (a
  sign-in, given its revision once at launch by `issue`; a refresh carrying the revision it
  read with the value) gives it, and is refused when it is not the current one, whenever its
  write lands. A writer that holds none may only write a slot that holds no value and was never
  removed: a write of a set slot, or of a removed one, must carry the revision it read (so a
  delayed write never re-creates a removed slot);
- refuses unless the row's workspace, when it has one, is the writer's;
- moves the revision up by one and the pointer to the new value (a removal: to none, leaving
  the row as a tombstone that is never deleted, so no revision is reused or restored).

So a value and its revision take effect together, in one transaction, or not at all: a refused
or failed write leaves an inert object, which the collector deletes (`collect`). Readers resolve
a slot through its pointer (`Slots`), so what they read is always the value of the revision
they read. A Job is given a copy of the value its launch read (the launcher's own Secret),
never a reference a later write could change.

A sign-in names itself (`writer`, its flow id), and its value's object is named from the
slot, the writer and the revision it holds (`value_ref`): a retried store of the same flow
after a lost answer finds the slot pointing at that very object, one past its revision, and is
answered as done; it never takes a revision again. Anything else written or removed since moved
the revision, and the retry is refused.
"""

from __future__ import annotations

import builtins
import hashlib
import secrets as _secrets
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sortyard.secrets.slots import default_name, keys_of, split
from sortyard.secrets.store import CredentialStore, CredentialStoreError

Conn = Any

STALE = (
    "credential {slot!r} was written or removed since this writer was given revision"
    " {held}: this write is refused (the slot is at revision {current})"
)
REQUIRED = (
    "credential {slot!r} holds a value or was removed (revision {current}): a write of it"
    " gives the revision it read (listCredentials' revision)"
)
FOREIGN = "credential {slot!r} is held by another workspace: this write is refused"
# How long a value no slot points at is kept before its object is deleted (seconds): a launch
# that read the pointer just before it moved still copies it.
GRACE = 600.0


class Refused(Exception):
    """A write whose revision is not the slot's current one, that gives none for a slot that
    needs one, or whose workspace does not hold the slot. `code`: `stale_revision`,
    `revision_required` or `foreign_slot`."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Slot:
    slot: str
    revision: int
    workspace_id: str | None
    deleted: bool
    pointer: str | None = None
    writer: str | None = None
    legacy: bool = False
    updated_at: datetime | None = None


_COLUMNS = "slot, revision, workspace_id, deleted, pointer, writer, legacy, updated_at"


def current(conn: Conn, slot: str) -> Slot | None:
    """The slot's row as it is now, unlocked; None for a slot never written."""
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.credential_slot WHERE slot = %s", [slot]
    ).fetchone()
    return Slot(*row) if row else None


def _locked(conn: Conn, slot: str) -> Slot:
    # A slot never written starts at revision 1, held by the workspace the registry
    # (`sortyard.model_credential`) says it is (one registered before its value is written).
    conn.execute(
        "INSERT INTO sortyard.credential_slot (slot, revision, workspace_id, deleted)"
        " VALUES (%s, 1, (SELECT workspace_id FROM sortyard.model_credential WHERE slot = %s),"
        " false) ON CONFLICT (slot) DO NOTHING",
        [slot, slot],
    )
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.credential_slot WHERE slot = %s FOR UPDATE", [slot]
    ).fetchone()
    return Slot(*row)


def observe(conn: Conn, slot: str) -> int:
    """The slot's revision as it is now (its row made first), in ``conn``'s transaction: what a
    sign-in's start is accepted against (`issue`'s ``expected``)."""
    return _locked(conn, slot).revision


def _check_owner(found: Slot, workspace_id: str) -> None:
    if found.workspace_id is not None and found.workspace_id != workspace_id:
        raise Refused(FOREIGN.format(slot=found.slot), "foreign_slot")


def issue(conn: Conn, slot: str, workspace_id: str, expected: int | None = None) -> int:
    """Give a sign-in of ``workspace_id`` its revision of ``slot``, once, at its launch: the
    slot's revision moves up by one (its value stays) and is the sign-in's from now on; the slot
    is held by the workspace (Refused when another holds it). Any write after this one (a
    removal, a rotation, another sign-in's issue) moves it again, and the sign-in's store is
    refused. ``expected``: the revision the slot was at when the sign-in was accepted
    (`observe`); refused unless the slot is still at it."""
    found = _locked(conn, slot)
    if expected is not None and expected != found.revision:
        raise Refused(
            STALE.format(slot=slot, held=expected, current=found.revision), "stale_revision"
        )
    _check_owner(found, workspace_id)
    row = conn.execute(
        "UPDATE sortyard.credential_slot SET revision = revision + 1, workspace_id = %s"
        " WHERE slot = %s AND revision = %s RETURNING revision",
        [workspace_id, slot, found.revision],
    ).fetchone()
    return int(row[0])


def value_ref(slot: str, writer: str | None = None, held: int | None = None) -> str:
    """The name of a new value object of ``slot``: one of its own for every write, but the same
    for a named writer's retries of one write (its writer and the revision it holds)."""
    if writer and held:
        digest = hashlib.sha256(f"{slot}\0{writer}\0{held}".encode()).hexdigest()[:24]
    else:
        digest = _secrets.token_hex(12)
    return f"sortyard-credential-v-{digest}"


@contextmanager
def _tx(conn: Conn | Callable[[], Any]) -> Iterator[Conn]:
    """A transaction: on a connection of its own (``conn`` is the database's connect
    callable), committed when the block ends; or a savepoint of a plain connection's."""
    if callable(conn) and not hasattr(conn, "execute"):
        with conn() as own, own.transaction():
            yield own
    else:
        with conn.transaction():
            yield conn


def write(
    conn: Conn | Callable[[], Any],
    store: CredentialStore,
    slot: str,
    workspace_id: str,
    held: int | None,
    files: Mapping[str, bytes] | None,
    *,
    writer: str | None = None,
    connect: Callable[[], Any] | None = None,
) -> int:
    """Write ``files`` to ``slot`` (None: remove its value) as a compare-and-set against
    ``held`` (see the module): the slot's new revision. Refused (nothing made live) when
    ``held`` is not the slot's revision, when a value write gives none for a slot that holds a
    value or was removed, or when another workspace holds the slot. ``conn``: the database's
    connect callable (each step commits on its own), or a connection: the compare-and-set runs
    in a savepoint of its transaction, so it commits with the caller's own writes (a registry
    row, its audit) or not at all. ``connect``, with a connection: where the new value's record
    is committed on its own before its object is made, so an object whose write the caller's
    transaction rolls back is still collected. ``writer``: a sign-in's flow id (`value_ref`)."""
    kind, _ = split(slot)
    ref = None
    own: Conn | Callable[[], Any] = connect if connect is not None else conn
    if files is not None:
        if set(files) != set(keys_of(kind)):
            raise ValueError(f"credential kind {kind!r} takes exactly the keys {keys_of(kind)}")
        ref = value_ref(slot, writer, held)
        # Recorded first (committed on its own when given a connect), so the object is never
        # lost track of: a failure from here on leaves it to the collector.
        with _tx(own) as tx:
            tx.execute(
                "INSERT INTO sortyard.credential_value (ref, slot, state) VALUES (%s, %s,"
                " 'pending') ON CONFLICT (ref) DO NOTHING",
                [ref, slot],
            )
        store.create(ref, slot, files)
    try:
        with _tx(conn) as tx:
            return _compare_and_set(tx, slot, workspace_id, held, ref, writer)
    except Refused:
        if ref is not None:
            with _tx(own) as tx:
                tx.execute(
                    "UPDATE sortyard.credential_value SET state = 'refused', changed_at = now()"
                    " WHERE ref = %s AND state = 'pending'",
                    [ref],
                )
        raise


def _compare_and_set(
    tx: Conn, slot: str, workspace_id: str, held: int | None, ref: str | None, writer: str | None
) -> int:
    found = _locked(tx, slot)
    if (
        ref is not None
        and held is not None
        and found.pointer == ref
        and found.revision == held + 1
        and not found.deleted
    ):
        return found.revision  # this very write took effect already (a retry): done
    if held is not None and held != found.revision:
        raise Refused(STALE.format(slot=slot, held=held, current=found.revision), "stale_revision")
    if held is None and (found.pointer is not None or (ref is not None and found.deleted)):
        # A write of a value, or a removal, of a slot that holds a value; or a value written
        # to a removed slot: each gives the revision it read, never takes the current one.
        raise Refused(REQUIRED.format(slot=slot, current=found.revision), "revision_required")
    _check_owner(found, workspace_id)
    if ref is not None:
        took = tx.execute(
            "UPDATE sortyard.credential_value SET state = 'live', changed_at = now()"
            " WHERE ref = %s AND state = 'pending' RETURNING ref",
            [ref],
        ).fetchone()
        if took is None:  # collected meanwhile (a write that took longer than the grace)
            raise CredentialStoreError(f"credential {slot}: its new value is gone; write again")
    if found.pointer is not None and found.pointer != ref:
        tx.execute(
            "UPDATE sortyard.credential_value SET state = 'superseded', changed_at = now()"
            " WHERE ref = %s",
            [found.pointer],
        )
    delete = ref is None
    row = tx.execute(
        "UPDATE sortyard.credential_slot SET revision = revision + 1, workspace_id = %s,"
        " deleted = %s, pointer = %s, writer = %s, legacy = false, updated_at = now()"
        " WHERE slot = %s AND revision = %s RETURNING revision",
        [None if delete else workspace_id, delete, ref, writer, slot, found.revision],
    ).fetchone()
    return int(row[0])


def refresh(
    conn: Conn | Callable[[], Any],
    store: CredentialStore,
    slot: str,
    workspace_id: str,
    held: int,
    files: Mapping[str, bytes],
) -> int:
    """A keeper's refresh of ``slot``: the revision it read with the value (``held``,
    required), compare-and-set at the write (`write`)."""
    if not isinstance(held, int) or isinstance(held, bool) or held < 1:
        raise Refused(STALE.format(slot=slot, held=held, current="?"), "stale_revision")
    return write(conn, store, slot, workspace_id, held, files)


# -- reads, through the pointer ------------------------------------------------------------


def _iso(when: datetime | None) -> str | None:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ") if when else None


def described(found: Slot | None) -> dict[str, Any]:
    """One credential as its slot's row tells it: set, keys, updated_at and status (None here;
    `Slots` adds a keeper's report of the value, when its store keeps one), the slot's
    `slot_revision`, `revision` (the writer that named itself: a sign-in's flow), and the value
    it holds (`generation`: what a capacity mark is bound to). Not set: `{set: False, keys:
    [], updated_at: None, status: None}` with the slot's revision when it has one (a removed
    slot's)."""
    if found is None or found.pointer is None:
        out: dict[str, Any] = {"set": False, "keys": [], "updated_at": None, "status": None}
        if found is not None:
            out["slot_revision"] = found.revision
        return out
    kind, _ = split(found.slot)
    out = {
        "set": True,
        "keys": sorted(keys_of(kind)),
        "updated_at": _iso(found.updated_at),
        "status": None,
        "slot_revision": found.revision,
        "generation": found.pointer,
    }
    if found.writer:
        out["revision"] = found.writer
    return out


def rows(conn: Conn, kind: str) -> list[Slot]:
    """Every slot of ``kind`` with a row, by name."""
    found = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.credential_slot WHERE slot LIKE %s ORDER BY slot",
        [kind.replace("_", r"\_") + "/%"],
    ).fetchall()
    return [Slot(*row) for row in found if split(row[0])[0] == kind]


class Slots:
    """The credentials as readers and writers see them: each slot resolved through its pointer
    in the database, its value in ``store``. ``conn``: a connection reads run on (the API's
    request's), or None to open one per read with ``connect``; writes go through `write` on
    ``connect`` (or ``conn``)."""

    def __init__(
        self,
        store: CredentialStore,
        connect: Callable[[], Any] | None = None,
        conn: Conn | None = None,
    ) -> None:
        if connect is None and conn is None:
            raise ValueError("Slots needs a database connection or connect callable")
        self.store, self._connect, self._conn = store, connect, conn

    @contextmanager
    def _reading(self) -> Iterator[Conn]:
        if self._conn is not None:
            yield self._conn
        else:
            assert self._connect is not None
            with self._connect() as own:
                yield own

    def _status(self, out: dict[str, Any]) -> dict[str, Any]:
        """``out`` with what a keeper last reported of its value, when the store keeps such
        reports (`status`, metadata only, never the value)."""
        report = getattr(self.store, "status", None)
        if out.get("generation") and callable(report):
            out["status"] = report(out["generation"])
        return out

    def describe(self, slot: str) -> dict[str, Any]:
        with self._reading() as conn:
            return self._status(described(current(conn, slot)))

    def list(self, kind: str) -> list[dict[str, Any]]:
        """Every set credential of ``kind``, by name: `[{name, ...describe}]`."""
        with self._reading() as conn:
            found = rows(conn, kind)
        return [
            self._status({"name": split(f.slot)[1], **described(f)})
            for f in found
            if f.pointer is not None
        ]

    def removed(self, kind: str) -> builtins.list[dict[str, Any]]:
        """Every removed credential of ``kind`` (a tombstone): `[{name, slot_revision}]`, the
        revision a new write of that name gives."""
        with self._reading() as conn:
            found = rows(conn, kind)
        return [{"name": split(f.slot)[1], "slot_revision": f.revision} for f in found if f.deleted]

    def pointer(self, slot: str) -> tuple[str, int] | None:
        """The value ``slot`` holds now and its revision; None when it holds none."""
        with self._reading() as conn:
            found = current(conn, slot)
        if found is None or found.pointer is None:
            return None
        return found.pointer, found.revision

    def read(self, slot: str) -> dict[str, bytes]:
        """A credential's files (kernel-side): `<kind>/<name>`, or a bare kind for its default
        credential (`slots.default_name`)."""
        from sortyard.secrets.slots import KINDS

        if slot in KINDS:
            name = default_name(entry["name"] for entry in self.list(slot))
            if not name:
                raise CredentialStoreError(f"credential {slot}/<default> is not set")
            slot = f"{slot}/{name}"
        found = self.pointer(slot)
        if found is None:
            raise CredentialStoreError(f"credential {slot} is not set")
        return self.store.fetch(found[0])

    def write(
        self,
        slot: str,
        workspace_id: str,
        held: int | None,
        files: Mapping[str, bytes] | None,
        *,
        writer: str | None = None,
    ) -> int:
        target: Any = self._connect if self._connect is not None else self._conn
        return write(target, self.store, slot, workspace_id, held, files, writer=writer)

    def write_in(
        self,
        conn: Conn,
        slot: str,
        workspace_id: str,
        held: int | None,
        files: Mapping[str, bytes] | None,
    ) -> int:
        """`write` with the compare-and-set in ``conn``'s transaction (it commits with the
        caller's own writes), the new value's record committed on its own first."""
        return write(conn, self.store, slot, workspace_id, held, files, connect=self._connect)


# -- kernel-side upkeep ----------------------------------------------------------------------


def collect(connect: Callable[[], Any], store: CredentialStore, grace: float = GRACE) -> int:
    """Delete the object of every value no slot has pointed at for ``grace`` seconds (superseded,
    refused, or left pending by a write that never finished), then its record: how many. A
    value is taken to `collecting` first, so no compare-and-set can make it live meanwhile; one
    whose object could not be deleted is tried again on the next pass. That a value a slot once
    held is gone is recorded first (`credential_gone`), and when it was, once it is: from then on
    nothing can tell it in a text that quotes it (SY-DEC-049)."""
    with connect() as conn, conn.transaction():
        refs = [
            row[0]
            for row in conn.execute(
                "WITH old AS (SELECT ref, state, changed_at FROM sortyard.credential_value"
                " WHERE state <> 'live'"
                " AND (state = 'collecting' OR changed_at < now() - make_interval(secs => %s))"
                " FOR UPDATE SKIP LOCKED),"
                " gone AS (INSERT INTO sortyard.credential_gone (ref, gone_at)"
                " SELECT ref, now() FROM old WHERE state = 'superseded'"
                " ON CONFLICT (ref) DO NOTHING)"
                " UPDATE sortyard.credential_value AS v SET state = 'collecting',"
                " changed_at = now() FROM old WHERE v.ref = old.ref RETURNING v.ref",
                [grace],
            ).fetchall()
        ]
    done = 0
    for ref in refs:
        try:
            store.discard(ref)
        except CredentialStoreError:
            continue  # tried again next pass
        with connect() as conn, conn.transaction():
            conn.execute(
                "DELETE FROM sortyard.credential_value WHERE ref = %s AND state = 'collecting'",
                [ref],
            )
            conn.execute(
                "UPDATE sortyard.credential_gone SET gone_at = now() WHERE ref = %s", [ref]
            )
        done += 1
    return done


def adopt(
    connect: Callable[[], Any],
    store: CredentialStore,
    legacy: Callable[[str], Mapping[str, Mapping[str, bytes] | None]],
    workspace_id: str | None,
    names: Callable[[str], Iterable[str]] | None = None,
    writers: Callable[[str], Mapping[str, str]] | None = None,
) -> list[str]:
    """Carry each value the earlier release stored (in its shared Secret of the kind, read by
    ``legacy``) over to a value of its own, once, by a compare-and-set like any write, at the
    revision read under the slot's lock: only a slot still marked `legacy`, or one with no row
    at all (stored there and never registered). A slot written or removed since is left alone.
    The slots carried over. ``names`` (optional): the names the earlier release's Secret of a
    kind holds, read without the values; when none of them, and no slot marked `legacy`,
    needs carrying over, the values are not read at all. ``writers`` (optional): the sign-in
    flow the earlier release recorded as each value's writer; a value a sign-in wrote is that
    sign-in's workspace's, whatever the registry (and so migration 0032's seed of the slot)
    says: the slot is held by that workspace before the value is carried over, and the write
    names the flow, so the registry follows it (`credential_precedence.adopt_revisions`)."""
    from sortyard.secrets.slots import KINDS

    done: list[str] = []
    for kind in KINDS:
        with connect() as conn:
            marked = {f.slot: f for f in rows(conn, kind)}
        if names is not None:
            wanted = [
                n
                for n in names(kind)
                if (row := marked.get(f"{kind}/{n}")) is None
                or (row.legacy and row.pointer is None and not row.deleted)
            ]
            if not wanted and not any(row.legacy for row in marked.values()):
                continue
        found = legacy(kind)
        flows = dict(writers(kind)) if writers is not None else {}
        for name, files in found.items():
            slot = f"{kind}/{name}"
            row = marked.get(slot)
            if row is not None and not (row.legacy and row.pointer is None and not row.deleted):
                continue
            owner = (row.workspace_id if row is not None else None) or workspace_id
            flow = flows.get(name) or None
            signed_in = _flow_workspace(connect, flow) if flow else None
            if files is None or (owner is None and signed_in is None):
                continue
            held = row.revision if row is not None else None
            if signed_in is not None and signed_in != owner:
                held = _reseat(connect, slot, signed_in, held)
                if held is None:
                    continue  # written or removed meanwhile: left alone
                owner = signed_in
            try:
                write(connect, store, slot, str(owner), held, files, writer=flow)
            except Refused:
                continue
            done.append(slot)
        # A slot marked legacy whose value is not there (or is an earlier format's) has nothing
        # to carry over: the mark is cleared (its revision kept).
        with connect() as conn, conn.transaction():
            for slot, row in marked.items():
                if row.legacy and found.get(split(slot)[1]) is None:
                    conn.execute(
                        "UPDATE sortyard.credential_slot SET legacy = false WHERE slot = %s"
                        " AND legacy AND pointer IS NULL",
                        [slot],
                    )
    return done


def _flow_workspace(connect: Callable[[], Any], flow: str) -> str | None:
    """The workspace whose sign-in ``flow`` is; None when no flow has that id."""
    with connect() as conn:
        row = conn.execute(
            "SELECT workspace_id FROM sortyard.sign_in_flow WHERE flow_id = %s", [flow]
        ).fetchone()
    return None if row is None else str(row[0])


def _reseat(
    connect: Callable[[], Any], slot: str, workspace_id: str, held: int | None
) -> int | None:
    """Hold a slot the earlier release's value of which a sign-in of ``workspace_id`` wrote by
    that workspace (its revision moved up by one), while it is still marked `legacy` with no
    value and at ``held`` (None: no row yet); the new revision, or None when it moved."""
    with connect() as conn, conn.transaction():
        found = _locked(conn, slot)
        if held is not None and (
            found.revision != held or not found.legacy or found.pointer is not None
        ):
            return None
        if found.pointer is not None or found.deleted:
            return None
        row = conn.execute(
            "UPDATE sortyard.credential_slot SET revision = revision + 1, workspace_id = %s"
            " WHERE slot = %s AND revision = %s RETURNING revision",
            [workspace_id, slot, found.revision],
        ).fetchone()
        return int(row[0])
