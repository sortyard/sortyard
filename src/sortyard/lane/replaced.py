"""The Jobs of replaced stays end early (sy-replaced-job-ends).

A person's request (a changed spec, a withdrawal, a restart, a wait) takes an item out of a stay
while that stay's Job still runs. `ReplacedJobs`, a loop of the kernel service of its own beside
the observer (a slow cluster never holds up a look at an open stay), shortens that Job's deadline
once, so Kubernetes ends it as one that ran out of time, with whatever ending the Job has at its
time limit: a command is killed at once, and its push keeps the grace it has there to push the
results (R5). Nothing is deleted here: the Job is collected, and then deleted, as any other (R4).

Ending a Job early never costs what it had written (R4). At a Job's deadline Kubernetes marks its
pod for deletion. The pod itself is held until collected, with its containers' results, but the
kubelet may remove their logs once they have ended. So a deadline is shortened only once the log
of every container was read into the kept log (`LogCollector.read_so_far`), whichever owner's the
Job is; one whose log cannot be read now keeps its deadline until a pass can. From then on the log
is read every `FOLLOW_EVERY` seconds until the Job was read to its end, so its last lines are kept
too; the log collector reads on with it, as with any log not ended.

Each pass starts from the Jobs that run now, not from a time limit of the stay's: Kubernetes
counts a Job's deadline from the Job's own start, so a Job may outlive its stay's. A change the
cluster refuses is made again on the next pass, for as long as the Job runs.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Collection
from datetime import datetime, timedelta
from typing import Any

from sortyard.kernel import states
from sortyard.kernel.store import Items
from sortyard.lane.joblog import LogCollector
from sortyard.lane.jobs import Jobs
from sortyard.lane.worker import FAILOVERS, job_name

log = logging.getLogger("sortyard.lane.replaced")

# A Job is made while its stay is open, so its stay was replaced after the Job was made: by this
# much less, for a create that was on its way as the stay closed and for clocks that differ.
MADE_BEFORE = timedelta(hours=1)
# How often the log of a Job ended early is read until its end, and for how long at most: past the
# longest grace a pod has to end in. After that it is left to the log collector's own passes.
FOLLOW_EVERY, FOLLOW_SECONDS = 2.0, states.COMMAND_PUSH_GRACE + 60


class ReplacedJobs:
    """Shortens the deadline of each running Job whose stay (of one of `owners`, every owner
    that launches worker Jobs) a person's request replaced. `collector` keeps their logs; None:
    no log is kept of any Job, and none is lost."""

    def __init__(
        self,
        jobs: Jobs,
        items: Items,
        owners: Collection[str],
        collector: LogCollector | None = None,
    ) -> None:
        self._jobs, self._items, self._owners = jobs, items, owners
        self._collector = collector
        #: The dispatches whose Job was ended early and is not read to its end yet, and until
        #: when this loop reads on (lost with the process: the collector's passes go on).
        self._following: dict[tuple[str, str, int], float] = {}
        #: The (workspace, item) of each item whose end is being recorded now: its stays are
        #: over, though its row does not say so until the record step has read GitHub.
        self.ending: set[tuple[str, str]] = set()

    def run_pass(self) -> int:
        """One pass; how many Jobs had their deadline shortened."""
        try:
            return self._shorten()
        finally:
            self._follow()

    def _shorten(self) -> int:
        running = {str(job["metadata"]["name"]): job for job in self._jobs.endable()}
        if not running:
            return 0
        made = min(
            datetime.fromisoformat(job["metadata"]["creationTimestamp"]) for job in running.values()
        )
        done = 0
        stays = self._items.replaced_stays(self._owners, made - MADE_BEFORE, self.ending.copy())
        for tenant, item, dispatch in stays:
            first = job_name(tenant, item, dispatch)
            for name in (first, *(f"{first}-f{n}" for n in range(1, FAILOVERS + 1))):
                if name not in running:
                    continue
                try:
                    if self._collector is not None and not self._collector.read_so_far(
                        tenant, item, dispatch, name
                    ):
                        log.warning("the replaced Job %s of %s runs on: log not read", name, item)
                        continue
                    if self._jobs.end_early(running[name]):
                        done += 1
                        self._following[(tenant, item, dispatch)] = (
                            time.monotonic() + FOLLOW_SECONDS
                        )
                except Exception as error:  # the others are ended all the same
                    log.warning("the replaced Job %s of %s not ended yet: %s", name, item, error)
        return done

    def _follow(self) -> None:
        """Read on the log of each Job ended early, until it was read to its end."""
        for key, until in list(self._following.items()):
            try:
                read = self._collector is None or self._collector.read_on(*key)
            except Exception as error:  # read again by the next pass
                log.warning("the log of the replaced Job of %s not read: %s", key[1], error)
                read = False
            if read or time.monotonic() > until:
                del self._following[key]

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        """Pass after pass until cancelled, `interval` seconds apart by `sleep`; `FOLLOW_EVERY`
        at most while a Job ended early is not read to its end."""
        while True:
            try:
                await asyncio.to_thread(self.run_pass)
            except Exception as error:  # the cluster or the database not read: next pass
                log.warning("replaced Jobs pass failed: %s: %s", type(error).__name__, error)
            await sleep(min(interval, FOLLOW_EVERY) if self._following else interval)
