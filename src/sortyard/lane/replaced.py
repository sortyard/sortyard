"""The Jobs of replaced stays end early (sy-replaced-job-ends).

A person's request (a changed spec, a withdrawal, a restart, a wait) takes an item out of a stay
while that stay's Job still runs. `ReplacedJobs`, a loop of the kernel service of its own beside
the observer (a slow cluster never holds up a look at an open stay), shortens that Job's deadline
once, so Kubernetes ends it as one that ran out of time, with whatever ending the Job has at its
time limit: a command is killed at once, and its push keeps the grace it has there to push the
results (R5). Nothing is deleted here: the Job is collected, and then deleted, as any other (R4).

Each pass starts from the Jobs that run now, not from a time limit of the stay's: Kubernetes
counts a Job's deadline from the Job's own start, so a Job may outlive its stay's. A change the
cluster refuses is made again on the next pass, for as long as the Job runs.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection
from datetime import datetime, timedelta
from typing import Any

from sortyard.kernel.store import Items
from sortyard.lane.jobs import Jobs, JobsError
from sortyard.lane.worker import FAILOVERS, job_name

log = logging.getLogger("sortyard.lane.replaced")

# A Job is made while its stay is open, so its stay was replaced after the Job was made: by this
# much less, for a create that was on its way as the stay closed and for clocks that differ.
MADE_BEFORE = timedelta(hours=1)


class ReplacedJobs:
    """Shortens the deadline of each running Job whose stay (of one of `owners`, every owner
    that launches worker Jobs) a person's request replaced."""

    def __init__(self, jobs: Jobs, items: Items, owners: Collection[str]) -> None:
        self._jobs, self._items, self._owners = jobs, items, owners
        #: The (workspace, item) of each item whose end is being recorded now: its stays are
        #: over, though its row does not say so until the record step has read GitHub.
        self.ending: set[tuple[str, str]] = set()

    def run_pass(self) -> int:
        """One pass; how many Jobs had their deadline shortened."""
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
                    done += self._jobs.end_early(running[name])
                except JobsError as error:  # the others are ended all the same
                    log.warning("the replaced Job %s of %s not ended yet: %s", name, item, error)
        return done

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        """Pass after pass until cancelled, `interval` seconds apart by `sleep`."""
        while True:
            try:
                await asyncio.to_thread(self.run_pass)
            except Exception as error:  # the cluster or the database not read: next pass
                log.warning("replaced Jobs pass failed: %s: %s", type(error).__name__, error)
            await sleep(interval)
