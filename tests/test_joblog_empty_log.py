"""Acceptance (sy-empty-log-lets-job-go): an item whose old Job lost its log finishes on its own.

The real API, kernel service, engine and worker entry point against the strict Kubernetes and
GitHub fakes (tests/runtime_harness.py). An item's build Job ends as the incident's did: its push
container's status has reason Unknown and exit code 255, its termination message names a whole
result, and its log reads empty from then on. The item is built again and goes on to
its merge; its end is recorded once that old Job is collected.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

ITEM = "EMPTY-1"
DIGEST = "5b" * 32


class LostLog:
    """The first build Job's pod, its push container ended and its log lost, in the cluster."""

    def __init__(self, w: World, minutes: float, refused: bool) -> None:
        self.w, self.minutes, self.refused = w, minutes, refused
        self.job = self.pod = ""
        self.reads = 0  # of its push container's log, whatever was answered
        self.failing = False  # the API server answers a read of it with an error
        self._finish, self._log = w.cluster.finish, w.cluster._log
        w.ends = self._ends
        w.cluster.finish = self._finished  # type: ignore[method-assign, assignment]
        w.cluster._log = self._read  # type: ignore[method-assign, assignment]

    def _ends(self, brief: Any, text: str, status: int, messages: Any) -> Any:
        if brief["mode"] == "build" and not self.job:  # its first build alone
            *before, last = text.split("\n")
            named = {**json.loads(last), "full": {"sha256": DIGEST, "findings": 1}}
            return "\n".join([*before, json.dumps(named)]), 255, messages
        return text, status, messages

    def _finished(self, job: str, message: str, exit_code: int = 0, **more: Any) -> None:
        with self.w.cluster._lock:
            self._finish(job, message, exit_code, **more)
            if DIGEST in message:
                self.job, self.pod = job, self.w.cluster._pod_of(job)["metadata"]["name"]
                self.w.cluster.printed[(self.pod, "push")] = []
                if self.refused:  # the kubelet cannot give it
                    self.w.cluster.unreadable.add((self.pod, "push"))
                self.ended(self.minutes)

    def ended(self, minutes: float) -> None:
        """Its push container ended this many minutes ago."""
        at = datetime.now(UTC) - timedelta(minutes=minutes)
        with self.w.cluster._lock:
            for made in self.w.cluster._pod_of(self.job)["status"]["containerStatuses"]:
                if made["name"] == "push":
                    made["state"]["terminated"] |= {
                        "reason": "Unknown",
                        "finishedAt": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }

    def _read(self, pod: str, query: dict[str, str]) -> tuple[int, Any]:
        if pod == self.pod and query.get("container") == "push":
            self.reads += 1
            if self.failing:
                return self.w.cluster._status(500, "InternalError", "the kubelet did not answer")
        return self._log(pod, query)

    def kept(self) -> list[Any]:
        """What the item's record says of the Job's whole result."""
        with self.w.connect() as conn:
            rows = conn.execute("SELECT results FROM sortyard.job_log").fetchall()
        source = f"{self.job}/{self.pod}"
        return [row[0][source] for row in rows if source in (row[0] or {})]


def run(
    tmp_path: pathlib.Path,
    minutes: float,
    check: Callable[[World, Service, LostLog], Any],
    refused: bool = False,
) -> None:
    async def scenario() -> None:
        async with world(tmp_path) as w:
            lost = LostLog(w, minutes, refused)
            assert w.admit(ITEM).status == 201
            service = Service(w)
            try:
                await check(w, service, lost)
            finally:
                await service.kill()

    asyncio.run(scenario())


async def merges(w: World, service: Service) -> None:
    """Its pull request is merged; whether its end is recorded is what the Job decides."""
    await drive(w, service, lambda: any(p.merged for p in w.repo.pulls), "the pull request merged")


async def still_kept(w: World, service: Service, lost: LostLog) -> None:
    """Each pass of the collector reads the Job's log again, and the Job is kept, its item's
    end not recorded."""
    for _ in range(2):
        before = lost.reads
        await service.collect_pass()
        assert lost.reads > before
    assert w.states()[ITEM] != "merged"
    assert lost.job in w.cluster.names("job")
    assert lost.kept() == []


async def finishes(w: World, service: Service, lost: LostLog) -> None:
    """The item's end is recorded, its Job let go, its result recorded as unavailable."""
    await drive(w, service, lambda: w.states()[ITEM] == "merged", "the item's end recorded", 60)
    assert w.path(ITEM)[-1] == "merged"
    assert lost.kept() == [{"sha256": DIGEST, "body": None}]
    assert lost.job not in w.cluster.names("job")


@requires_postgres
def test_an_empty_log_is_read_again_for_15_minutes_then_its_item_finishes(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2, then CASE 1. Before 15 minutes the Job is kept and its log read again; from 15
    minutes after its container ended the result is recorded unavailable and the item ends."""

    async def check(w: World, service: Service, lost: LostLog) -> None:
        await merges(w, service)
        lost.ended(13)
        await still_kept(w, service, lost)
        lost.ended(15)
        await finishes(w, service, lost)

    run(tmp_path, 0, check)


@requires_postgres
def test_a_refused_or_failed_read_is_not_an_empty_log(tmp_path: pathlib.Path) -> None:
    """CASE 3. Long after its container ended, a log whose read is refused, or fails, keeps the
    Job; the first good read, which is empty, lets the item end."""

    async def check(w: World, service: Service, lost: LostLog) -> None:
        await merges(w, service)
        await still_kept(w, service, lost)
        lost.failing = True
        await still_kept(w, service, lost)
        lost.failing = False
        w.cluster.unreadable.clear()
        await finishes(w, service, lost)

    run(tmp_path, 60, check, refused=True)
