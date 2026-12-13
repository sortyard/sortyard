"""The operator drain (sy-operator-drain): no new worker Job in a workspace until resume.

An operator starts a drain through the API with a reason (startDrain), which writes the
workspace's row of `sortyard.drain` (migration 0035) and an audit entry; resume (resumeDrain),
also with a reason, deletes the row and writes another. Nothing else ends it: the row outlives a
kernel or API restart and an install, and has no time limit.

While it is in force the kernel makes no new worker Job in the workspace:

- the launcher answers a dispatch that has no Job yet `held()` (`sortyard.lane.worker`), and a
  capacity failover makes no Job in place on another credential;
- the planner's probe Jobs are not launched: its owners answer held too;
- the scheduler grants no slot, so queued items keep their places and are granted in their
  usual order after resume.

A held stay is not failed, withdrawn or timed out: the item workflow (`sortyard.kernel.item`)
waits for the resume signal (`RESUME_SIGNAL`, sent by resumeDrain to the workspace's items, or
`LOOK_AGAIN` passing), asks its owner again, and moves the stay's deadline on by the time it was
held, so its limit does not count the drained time. Jobs already running finish, and are
observed, collected and audited as usual.

`Watch` is the kernel's look at a drain in force, once per observer pass: whether the workspace
is quiet (no worker Job active and none still being collected), and which Jobs are not, written
on the drain's row for the API's read (getDrain).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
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
_ALL = "SELECT workspace_id, started_at FROM sortyard.drain"
_ITEMS = "SELECT id FROM sortyard.item WHERE workspace_id = %s ORDER BY id"
_LOOKED = (
    "UPDATE sortyard.drain SET quiet = %s, jobs = %s, checked_at = now()"
    " WHERE workspace_id = %s AND started_at = %s"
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
        return owner(call)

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
