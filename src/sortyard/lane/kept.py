"""The volumes command items keep across their restarts, and when each is deleted
(sy-command-runs-resume).

A command spec with `keep: true` has one volume of its own, made at its first launch
(`sortyard.lane.worker.kept_claim`) and mounted at the checkout's `.run` in every Job of that item.
`KeptVolumes`, once per observer pass, deletes each one:

- when its item is delivered: only a command that exited 0 and whose results were pushed (or that
  left none) is;
- or `KEPT_FOR` after its last run ended. That covers a withdrawn item: a volume is made by a run
  alone, and a withdrawal ends the run it finds, so it never comes before the last run's end.

A volume whose item is running, or that names an item this database does not hold (another
install's, in a shared namespace), is left alone. Each decision is made under the item's lock, the
one its launches take, so no volume is deleted under a run that is just starting. Nothing here, or
anywhere in Sortyard, reads what a volume holds.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import timedelta
from typing import Any

from sortyard.kernel.states import COMMAND_OWNER, DELIVERED, StateTable
from sortyard.lane.jobs import Jobs, JobsError, KeptVolume

log = logging.getLogger(__name__)

KEPT_FOR = timedelta(days=14)

# Where the item is, whether a run of it is open, and when its last one ended.
_RUNS = (
    "SELECT i.state, COALESCE(bool_or(r.left_at IS NULL), false), max(r.left_at)"
    " FROM sortyard.item AS i"
    " JOIN sortyard.item_run AS r ON (r.workspace_id, r.item_id) = (i.workspace_id, i.id)"
    " WHERE i.workspace_id = %s AND i.id = %s AND r.owner = %s GROUP BY i.state"
)


class KeptVolumes:
    """`serial` holds an item's lock (`Items.serial`), `table` gives its pinned state table, and
    `configured` says whether this install names a storage class: one that names none may still
    hold volumes from when it did, but a cluster that refuses to list them is no fault there."""

    def __init__(
        self,
        jobs: Jobs,
        connect: Callable[[], Any],
        serial: Callable[[str, str], AbstractContextManager[Any]],
        table: Callable[[str, str], StateTable | None],
        *,
        configured: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._jobs, self._connect, self._serial, self._table = jobs, connect, serial, table
        self._configured, self._clock = configured, clock

    def run_pass(self) -> list[str]:
        """Delete every volume that is due; their names. One that fails is tried again on the
        next pass, and stops no other."""
        try:
            kept = self._jobs.kept_volumes()
        except JobsError as error:
            log.log(
                logging.WARNING if self._configured else logging.DEBUG,
                "the kept volumes were not listed: %s",
                error,
            )
            return []
        gone = []
        for volume in kept:
            try:
                with self._serial(volume.tenant, volume.item):
                    if self._due(volume):
                        self._jobs.delete_volume(volume)
                        gone.append(volume.name)
                        log.info("deleted %s, the kept volume of %s", volume.name, volume.item)
            except Exception as error:
                log.warning("the kept volume %s not deleted: %s", volume.name, error)
        return gone

    def _due(self, volume: KeptVolume) -> bool:
        with self._connect() as conn:
            row = conn.execute(_RUNS, (volume.tenant, volume.item, COMMAND_OWNER)).fetchone()
        if row is None:  # no run recorded, or not an item of this database
            return False
        state, running, ended = row
        if running or ended is None:
            return False
        table = self._table(volume.tenant, volume.item)
        states: Mapping[str, Any] = table.states if table is not None else {}
        if state in states and states[state].lifecycle == DELIVERED:
            return True
        return bool(self._clock() - ended.timestamp() >= KEPT_FOR.total_seconds())
