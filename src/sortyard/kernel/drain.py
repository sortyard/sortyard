"""The operator drain (sy-operator-drain): no new worker Job in a workspace until resume.

An operator starts a drain through the API with a reason (startDrain), which writes the
workspace's row of `sortyard.drain` (migration 0035) and an audit entry; resume (resumeDrain),
also with a reason, deletes the row and writes another. Nothing else ends it: the row outlives a
kernel or API restart and an install, and has no time limit.

While it is in force the kernel makes no new worker Job in the workspace:

- every worker Job create (the launcher's, a capacity failover's, a probe's) holds `gate`: the
  drain is read under its lock, held shared until the create is done, and startDrain takes it
  exclusively, so no Job lands after a start returned. A refused create raises `Drained`;
- the launcher answers a dispatch that has no Job yet `held()` (`sortyard.lane.worker`), and a
  capacity failover is held in its stage, its replacement made by a look after resume;
- the planner's probe Jobs are not launched: its owners answer held too;
- the scheduler grants no slot, and its ranking leaves the workspace's items out, so another
  workspace on the lane takes a free slot; queued items keep their places and are granted in
  their usual order after resume.

A held stay is not failed, withdrawn or timed out: the item workflow (`sortyard.kernel.item`)
waits for the resume signal (`RESUME_SIGNAL`, sent by resumeDrain to the workspace's items, or
`LOOK_AGAIN` passing), asks its owner again with no limit armed, and moves the stay's deadline on
by all the time it was held, so its limit does not count the drained time. The moved deadline is
saved on the run (`extend`). Jobs already running finish, and are observed, collected and
audited as usual.

`Watch` is the kernel's look at a drain in force, once per observer pass: whether the workspace
is quiet (no worker Job active and none still being collected), and which Jobs are not, written
on the drain's row for the API's read (getDrain). It reads only: a Job counts as collected once
the collector, after its final audit, marked it drained on its kept log.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from datetime import timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

log = logging.getLogger("sortyard.kernel.drain")

#: The key of an owner's reply that says its dispatch is held by the drain, and its value.
HELD, DRAIN = "held", "drain"
#: The signal resumeDrain sends each item of the workspace: a held stay asks its owner again.
RESUME_SIGNAL = "sortyard.item.resume"
#: How long a held stay waits for that signal before it asks its owner again all the same.
LOOK_AGAIN = timedelta(seconds=30)

_IN_FORCE = "SELECT 1 FROM sortyard.drain WHERE workspace_id = %s"
#: The lock startDrain takes (exclusive, for its transaction) and every Job creation in the
#: workspace takes shared around its read of the drain and its create (`gate`): a start that has
#: returned is a dispatch boundary, no create that read "not drained" can land after it.
LOCK = "SELECT pg_advisory_xact_lock(hashtext(%s))"
_SHARED = "SELECT pg_advisory_xact_lock_shared(hashtext(%s))"
_READY = "SELECT to_regclass('sortyard.drain') IS NOT NULL"
#: A run's deadline moved on by the time its stay was held (`extend`; migration 0035).
_MOVED = "SELECT sortyard.drain_moved_deadline(%s, %s, %s, %s)"
#: The key of an owner's call that says its stay was held by a drain (its deadline moved on).
MOVED = "drained_seconds"
_ALL = "SELECT workspace_id, started_at FROM sortyard.drain"
_ITEMS = "SELECT id FROM sortyard.item WHERE workspace_id = %s ORDER BY id"
_LOOKED = (
    "UPDATE sortyard.drain SET quiet = %s, jobs = %s, checked_at = now()"
    " WHERE workspace_id = %s AND started_at = %s"
)


def lock_key(tenant: str) -> str:
    return f"drain:{tenant}"


class Drained(Exception):
    """A drain is in force in the workspace: no new worker Job is made there."""

    def __init__(self, tenant: str) -> None:
        super().__init__(f"an operator drain is in force in {tenant}: no new worker Job")
        self.tenant = tenant


#: Held around a worker Job's creation in a workspace (tenant): raises `Drained` when a drain
#: is in force there, else holds the drain's lock shared until the block (the create) is done.
Gate = Callable[[str], AbstractContextManager[None]]


def gate(connect: Callable[[], Any]) -> Gate:
    """The `Gate` of the database `connect` opens: the read of the drain and the create it
    guards are one step against startDrain, which takes the same lock exclusively before it
    writes the drain. A database without the table (before its migration) has no drain."""

    @contextmanager
    def creating(tenant: str) -> Iterator[None]:
        with connect() as conn:
            if conn.execute(_READY).fetchone()[0]:
                conn.execute(_SHARED, (lock_key(tenant),))
                if conn.execute(_IN_FORCE, (tenant,)).fetchone() is not None:
                    raise Drained(tenant)
            yield  # the lock is held until this transaction ends, after the create

    return creating


def extend(connect: Callable[[], Any], call: Mapping[str, Any]) -> None:
    """Save a held stay's moved deadline on its open run (the runs API and the observer read
    it there), when the workflow's call says the stay was held (`MOVED`)."""
    if not call.get(MOVED) or not call.get("deadline") or call.get("dispatch") is None:
        return
    with connect() as conn:
        conn.execute(
            _MOVED, (call["tenant"], call["item"], int(call["dispatch"]), call["deadline"])
        )


def held() -> dict[str, Any]:
    """The reply of an owner whose dispatch the drain holds: no outcome."""
    return {HELD: DRAIN}


def is_held(reply: Any) -> bool:
    return isinstance(reply, Mapping) and reply.get(HELD) == DRAIN and "outcome" not in reply


def in_force(connect: Callable[[], Any]) -> Callable[[str], bool]:
    """Whether a drain is in force in a workspace, read now. A database without the table (a
    kernel started before its migration) has none."""

    def drained(tenant: str) -> bool:
        try:
            with connect() as conn:
                return conn.execute(_IN_FORCE, (tenant,)).fetchone() is not None
        except psycopg.errors.UndefinedTable:
            return False

    return drained


def holding(owner: Callable[[Any], Any], drained: Callable[[str], bool]) -> Callable[[Any], Any]:
    """`owner`, answering held while a drain is in force in the call's workspace."""

    def held_owner(call: Mapping[str, Any]) -> Any:
        if drained(str(call["tenant"])):
            return held()
        try:
            return owner(call)
        except Drained:  # a drain started since the read: the Job it would make is refused
            return held()

    return held_owner


def waiting(look: Callable[[Any], Any], drained: Callable[[str], bool]) -> Callable[[Any], Any]:
    """`look`, answering nothing while a drain is in force in the stay's workspace."""

    def waited(stay: Mapping[str, Any]) -> Any:
        return None if drained(str(stay["tenant"])) else look(stay)

    return waited


#: One Job of the workspace as the watch reads it: (tenant, item, job name) -> its state:
#: "active", "collecting", or None (ended and collected, or gone).
JobState = Callable[[str, str, str], str | None]
#: The names of an item's Jobs (tenant, item).
ItemJobs = Callable[[str, str], list[str]]


class Watch:
    """Whether each drained workspace is quiet, written on its drain's row each pass."""

    def __init__(self, connect: Callable[[], Any], jobs: ItemJobs, state: JobState) -> None:
        self._connect, self._jobs, self._state = connect, jobs, state

    def run_pass(self) -> None:
        try:
            with self._connect() as conn:
                drains = conn.execute(_ALL).fetchall()
        except psycopg.errors.UndefinedTable:
            return
        for tenant, started in drains:
            try:
                self._look(str(tenant), started)
            except Exception as error:  # read again next pass; quiet is not claimed meanwhile
                log.warning("drain of %s: %s: %s", tenant, type(error).__name__, error)

    def _look(self, tenant: str, started: Any) -> None:
        with self._connect() as conn:
            items = [str(row[0]) for row in conn.execute(_ITEMS, (tenant,)).fetchall()]
        running: list[dict[str, str]] = []
        for item in items:
            for name in self._jobs(tenant, item):
                state = self._state(tenant, item, name)
                if state is not None:
                    running.append({"job": name, "item": item, "state": state})
        with self._connect() as conn:
            conn.execute(_LOOKED, (not running, Jsonb(running), tenant, started))
