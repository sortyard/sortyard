"""The log collector: a worker Job's log, kept masked (owner intent I123, the job-log addendum).

A loop of the kernel service of its own, beside the observer and never in its way: the observer
turns Jobs into outcomes and never waits on a pod's log. Each pass, within its own time
budget (`PASS_SECONDS`):

- every open stay of a worker owner (`WORKER_OWNERS`: a build, a fix or a review) has a log
  (`JobLogs.open`), so a reader that follows the item finds the dispatch before its first line;
- every log that has not ended is read on: each Job of its dispatch (`job_name`, then the
  failover Jobs `-f1`, `-f2`... that exist), each container of the Job's pod (clone, agent,
  push), from where it was kept to (its cursor, `sortyard.job_log_cursor`);
- a log whose stay has closed (and whose Jobs have all ended) ends once each of its Jobs was
  read to its end after it ended (`drained`); when a Job or its pod is gone before that, it ends
  `incomplete`, which getItemLog says, so a reader never waits on lines that cannot come.

What is new in one read of a container is masked as one block with the one redaction (S1; the
kernel is handed it as `mask`), so a credential the redaction recognises across a newline is
masked whole. Lines that may start one whose rest is not printed yet (an open private key, an
assignment whose value is on the next line) and a line not ended yet are held back, unkept, until
the next read gives their rest; the cursor is the last line kept, so a collector that restarts
reads them again from the pod and keeps no state of its own. Held lines are bounded
(`HOLD_LINES`, `HOLD_BYTES`): past that, and once the Job has ended, everything is masked and
kept. A dispatch keeps at most `LOG_CAP` bytes (sortyard.kernel.store), then one marker line.

A read asks for up to `READ_CAP` bytes, well past that cap, from a little before the last kept
line (`OVERLAP` seconds: the pod's clock and ours may differ, and what is read twice is passed
over by its time and count), so a burst never pins the read to a prefix it already kept. Any
failure is logged and that log is read again next pass; it ends only on a read that succeeded.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sortyard.kernel.store import WORKER_OWNERS, Cursor, JobLogs, PendingLine, PendingRead
from sortyard.lane.jobs import RUNNING, Jobs, JobStatus
from sortyard.lane.worker import FAILOVERS, item_label, job_name

log = logging.getLogger("sortyard.lane.joblog")

READ_CAP, OVERLAP = 16 * 1024 * 1024, 2
HOLD_LINES, HOLD_BYTES = 64, 16 * 1024
PASS_SECONDS = 10.0
# A line read with timestamps: the RFC 3339 time it was printed, a space, the text.
_STAMPED = re.compile(
    r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d) ?(.*)", re.DOTALL
)
_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
# A line whose credential value may be on the next line: a name naming a credential, or an
# Authorization header or scheme, then `:` or `=` (or the scheme), and nothing after it.
_OPEN_VALUE = re.compile(
    r"(?i)(?:(?:token|secret|password|passwd|credential|api[_-]?key|authorization)"
    r"[A-Za-z0-9_.-]*[\"']?\s*[:=]|\b(?:bearer|basic))\s*[\"']?\s*$"
)
# Masks credential-shaped text (sortyard.redaction.masked).
Mask = Callable[[str], str]
Line = tuple[datetime, str]


def stamped(line: str) -> tuple[datetime | None, str]:
    """A log line read with timestamps: when it was printed (to the microsecond), its text."""
    found = _STAMPED.fullmatch(line)
    if found is None:
        return None, line
    whole, fraction, zone, text = found.groups()
    micro = (fraction or "0")[:6].ljust(6, "0")
    return datetime.fromisoformat(f"{whole}.{micro}{'+00:00' if zone == 'Z' else zone}"), text


def _held_from(lines: Sequence[Line]) -> int:
    """Where the lines that may start a credential not printed whole yet begin (len: none)."""
    begin = None
    for index, (_, text) in enumerate(lines):
        if _open_key(text):
            begin = index if begin is None else begin
        elif _KEY_END.search(text):
            begin = None
    if begin is None and lines and _OPEN_VALUE.search(lines[-1][1]):
        begin = len(lines) - 1
    if begin is None:
        return len(lines)
    while begin > 0 and _OPEN_VALUE.search(lines[begin - 1][1]):
        begin -= 1  # a name whose value is the held line: held with it
    rest = lines[begin:]
    if len(rest) > HOLD_LINES or sum(len(text.encode()) for _, text in rest) > HOLD_BYTES:
        return len(lines)  # held long enough: masked as it is
    return begin


def take(
    text: str, was: Cursor | None, *, final: bool, mask: Mask
) -> tuple[list[Line], Cursor | None]:
    """From one read of a container's log: the lines to keep, masked, and the cursor after
    them (None: nothing new to keep). `was` is the cursor kept so far; `final` when the Job
    has ended, so nothing is held back."""
    lines, cursor, _ = take_placed(text, was, final=final, mask=mask)
    return [(line[0], line[2]) for line in lines], cursor


def take_placed(
    text: str, was: Cursor | None, *, final: bool, mask: Mask
) -> tuple[list[PendingLine], Cursor | None, list[PendingLine]]:
    """`take`, each line with the cursor after it: so what of the read a cursor that moved
    since has not reached yet is known line by line. Third, the lines held back (those that
    may start a credential, and a last line not ended yet), masked as they are, each with
    the cursor it would have: kept pending as evidence, never kept while their source can
    still give their rest."""
    pieces = text.split("\n")
    tail = pieces.pop()  # "" after a last newline; else a line not ended yet
    if tail:
        pieces.append(tail)
    at_was, seen = was if was is not None else (None, 0)
    fresh: list[Line] = []
    passed = 0  # lines read again at the cursor's time
    last = at_was
    unended = False  # the read's last fresh line is one not ended yet
    for index, piece in enumerate(pieces):
        at, said = stamped(piece)
        at = at or last or datetime.now(UTC)
        last = at
        if at_was is not None and (at < at_was or (at == at_was and passed < seen)):
            passed += at == at_was
            continue
        fresh.append((at, said))
        unended = bool(tail) and not final and index == len(pieces) - 1
    whole = fresh[:-1] if unended else fresh
    cut = len(whole) if final else _held_from(whole)
    # The cursor after each line: its time, and how many lines of the read have that time
    # (one pass: a running count per time).
    places: list[Cursor] = []
    counts: dict[datetime, int] = {}
    for at, _ in fresh:
        counts[at] = counts.get(at, seen if at == at_was else 0) + 1
        places.append((at, counts[at]))
    kept = _masked(fresh[:cut], places[:cut], mask)
    held = _masked(fresh[cut:], places[cut:], mask)
    return kept, (places[cut - 1] if cut else None), held


def _masked(lines: Sequence[Line], places: Sequence[Cursor], mask: Mask) -> list[PendingLine]:
    out: list[PendingLine] = []
    start = 0
    for group in _records(lines):
        block = mask("\n".join(said for _, said in group))
        parts = block.split("\n")
        spots = places[start : start + len(group)]
        start += len(group)
        if len(parts) == len(group):
            out += [(line[0], spots[n], parts[n]) for n, line in enumerate(group)]
        else:  # a credential spanned its lines: one record, from its first line's place
            out.append((group[0][0], spots[-1], block, spots[0]))
    return out


def _records(lines: Sequence[Line]) -> list[Sequence[Line]]:
    """The lines in the runs the redaction masks as one: a name with its value on the next line,
    a private key from its BEGIN line to its END line (either leading into the other); every
    other line alone."""
    runs: list[Sequence[Line]] = []
    start = 0
    while start < len(lines):
        stop = start + 1
        # Whether the run so far has a BEGIN line with no END line after it, line by line (no
        # match spans a newline): each line once, however long the run.
        opened = _still_open(False, lines[start][1])
        while stop < len(lines) and (_OPEN_VALUE.search(lines[stop - 1][1]) or opened):
            opened = _still_open(opened, lines[stop][1])
            stop += 1
        runs.append(lines[start:stop])
        start = stop
    return runs


def _still_open(opened: bool, text: str) -> bool:
    """Whether a private key is open after the line `text`, given whether it was before it."""
    begins = [m.end() for m in _KEY_BEGIN.finditer(text)]
    if begins:
        return not _KEY_END.search(text, begins[-1])
    return opened and not _KEY_END.search(text)


def _open_key(text: str) -> bool:
    """Whether `text` has a private key's BEGIN line with no END line after it."""
    opened = [m.end() for m in _KEY_BEGIN.finditer(text)]
    return bool(opened) and not _KEY_END.search(text, opened[-1])


def failover_names(first: str) -> list[str]:
    """The names a dispatch's Jobs may have: its first Job's, then each failover's."""
    return [first, *(f"{first}-f{n}" for n in range(1, FAILOVERS + 1))]


class LogCollector:
    """Reads and keeps every unfinished dispatch log, a pass at a time."""

    def __init__(
        self,
        *,
        jobs: Jobs,
        logs: JobLogs,
        stays: Callable[[], Iterable[Mapping[str, Any]]],
        mask: Mask,
        budget: float = PASS_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        audit: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self._jobs, self._logs, self._stays, self._mask = jobs, logs, stays, mask
        self._budget, self._clock = budget, clock
        # Audits a Job that has ended from its containers' own results (tenant, item, Job;
        # `Launcher.audit_ended`), asked before its log is marked read to its end: so a Job's
        # push, report and use are recorded whatever the item's state (R4). None: not asked.
        self._audit = audit

    def run_pass(self) -> int:
        """One pass; how many lines were kept."""
        open_now = {
            (str(stay["tenant"]), str(stay["item"]), int(stay["dispatch"]))
            for stay in self._stays()
            if stay.get("owner") in WORKER_OWNERS
        }
        for key in sorted(open_now):
            self._logs.open(*key)
        started, kept = self._clock(), 0
        for key in self._logs.unfinished():
            if self._clock() - started > self._budget:
                break  # the rest next pass
            try:
                kept += self.collect(*key, stay_open=key in open_now)
            except Exception as error:
                log.warning(
                    "keeping the log of %s (dispatch %s) failed: %s: %s",
                    key[1],
                    key[2],
                    type(error).__name__,
                    error,
                )
        return kept

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        """Pass after pass until cancelled, `interval` seconds apart by `sleep`."""
        while True:
            try:
                await asyncio.to_thread(self.run_pass)
            except Exception as error:  # the database could not be read: next pass
                log.warning("log collector pass failed: %s: %s", type(error).__name__, error)
            await sleep(interval)

    def _chain(self, tenant: str, item: str, dispatch: int) -> list[str]:
        """The dispatch's Jobs that exist: the first, then its failovers, in order. Listed by
        the item's label, so a failover is found though an earlier Job of the chain was
        deleted already (a sweep deletes each once collected, while a later one still runs)."""
        first = job_name(tenant, item, dispatch)
        order = {name: n for n, name in enumerate(failover_names(first))}
        listed = self._jobs.earlier(item_label(tenant, item), dispatch + 1)
        return sorted((name for name in listed if name in order), key=order.__getitem__)

    def _results(self, name: str) -> JobStatus | None:
        """The Job's status with each of its pods as read now (`KubeJobs.results`)."""
        results = getattr(self._jobs, "results", None)
        return results(name) if results is not None else self._jobs.status(name)

    @staticmethod
    def _ended(status: JobStatus | None) -> bool:
        return status is None or (status.phase != RUNNING and status.final)

    def collect(self, tenant: str, item: str, dispatch: int, *, stay_open: bool) -> int:
        """Read on the dispatch's log; end it once its stay has closed. Lines kept."""
        # What an earlier attempt read and could not keep is kept first, whether or not its
        # Job or pod is still there (raises: the log is read again next pass).
        kept = self._settle(tenant, item, dispatch)
        state = self._logs.state(tenant, item, dispatch)
        if state.done:
            # Cut at the cap: no new read is stored, but every read pending still is. What a
            # read held back is kept once every Job has ended (its source gives no more).
            if (
                state.truncated
                and not stay_open
                and self._logs.pending(tenant, item, dispatch)
                and all(self._ended(self._results(n)) for n in self._chain(tenant, item, dispatch))
            ):
                kept += self._settle(tenant, item, dispatch, held=True)
            return kept
        lost, running = False, False
        for name in self._chain(tenant, item, dispatch):
            if name in state.drained:
                continue
            status = self._results(name)
            # Ended only once its controller makes no pod (its condition) and every pod's every
            # container has ended, read fresh now (`JobStatus.final`): a container still running
            # prints on, whatever the Job's condition says.
            ended = self._ended(status)
            running = running or not ended
            read = self._read(tenant, item, dispatch, name, status, final=ended)
            if read is None:
                lost = lost or ended  # its pod is gone: its last lines cannot be read
                continue
            kept += read
            if ended:
                if status is not None and self._audit is not None:
                    self._audit(tenant, item, name)  # raises: not marked, read again
                self._logs.drained(tenant, item, dispatch, name)
        if not stay_open and not running:  # a Job that outlived its stay is read until it ends
            drained = self._logs.state(tenant, item, dispatch).drained
            # Whole once each Job that is still there, and at least one, was read to its end.
            whole = (
                not lost
                and bool(drained)
                and set(self._chain(tenant, item, dispatch)) <= {*drained}
            )
            # Every Job has ended: what a read held back (a line not ended, a credential's
            # start) whose source could not give its rest is kept as it was read, before the
            # log ends, so no byte read is lost to the end or a gap (CASE 4).
            kept += self._settle(tenant, item, dispatch, held=True)
            self._logs.end(tenant, item, dispatch, incomplete=not whole)
        return kept

    def final_read(
        self, tenant: str, item: str, dispatch: int, job: str, status: JobStatus
    ) -> bool:
        """Before the Job's pods are let go (R4): each pod `status` read and collected, every
        one final, has its log read to its end now, whatever a cached marker says (`drained`,
        the log's end), and every line read is in the kept log: each container's cursor there
        reaches the last line read. A line the kept log did not take (it had ended already)
        is not collected, so the Job is kept; only lines past the dispatch's cap (`LOG_CAP`,
        cut with its marker line) are not kept by design. Whether every one was."""
        if status.unstarted:
            return True  # its pods never started: they printed nothing
        pods = tuple(getattr(status, "pods", ()) or ())
        if not pods or not all(pod.final for pod in pods):
            return False
        self._logs.open(tenant, item, dispatch)
        for pod in pods:
            reached: dict[str, Cursor] = {}
            answered: set[str] = set()
            read = self._read_pod(
                tenant, item, dispatch, job, pod.name, final=True, into=reached, answered=answered
            )
            if read is None or not self._kept_to(tenant, item, dispatch, job, pod.name, reached):
                return False
            # Every container that ran (each has ended, its result read) had its log read: one
            # whose read was refused (the kubelet could not give it) is not collected.
            if not set(pod.messages) | set(pod.exits) <= answered:
                return False
        # Read to its end now: marked, so the collector, finding the Job gone, ends its log
        # whole rather than incomplete.
        self._logs.drained(tenant, item, dispatch, job)
        return True

    def _kept_to(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        job: str,
        pod: str,
        reached: Mapping[str, Cursor],
    ) -> bool:
        """Whether the kept log holds every line read of the Job's pod `pod`, by container up
        to `reached`, or was cut at its cap first."""
        state = self._logs.state(tenant, item, dispatch)
        if not state.kept:
            return True
        # A read not kept yet (this attempt's or an earlier one's), whatever this read gave,
        # cut at the cap or not: the cap stops new reads being stored, never a pending one.
        if self._logs.pending(tenant, item, dispatch, f"{job}/{pod}"):
            return False
        if state.truncated:
            return True  # what this read gave past the cut is not stored, by design
        if not reached:
            return True
        cursors = self._logs.cursors(tenant, item, dispatch, f"{job}/{pod}")
        return all(step in cursors and cursors[step] >= cursor for step, cursor in reached.items())

    def _settle(
        self, tenant: str, item: str, dispatch: int, job: str | None = None, *, held: bool = False
    ) -> int:
        """Keep the pending reads of the dispatch (of the Job's pod `job` when given): by
        container, from its cursor as it is now to the end of its every pending read's lines
        (`JobLogs.keep` takes each line past the cursor from them), and let go the reads that
        cursor reaches. Lines a read held back are kept only when `held` (their source can
        give no more). Lines kept."""
        groups: dict[tuple[str, str], list[PendingRead]] = {}
        for read in self._logs.pending(tenant, item, dispatch, job):
            groups.setdefault((read.job, read.container), []).append(read)
        kept = 0
        for (name, step), reads in groups.items():
            now = self._logs.cursors(tenant, item, dispatch, name).get(step)
            ends = [read.to if held else read.kept_to for read in reads]
            target = max((end for end in ends if end is not None), default=None)
            if now is not None and (target is None or target <= now):
                if not any(read.to <= now for read in reads):
                    continue  # nothing past the cursor to keep, nothing it reaches
                target = now
            if target is None:
                continue
            kept += self._logs.keep(tenant, item, dispatch, name, step, now, [], target)
        return kept

    def _read(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        job: str,
        status: JobStatus | None,
        *,
        final: bool,
    ) -> int | None:
        """Keep what every pod of the Job printed since their cursors; None: no pod, or one
        whose log could not be read (gone)."""
        pods = tuple(getattr(status, "pods", ()) or ()) if status is not None else ()
        if not pods:
            return None
        kept = 0
        for pod in pods:
            read = self._read_pod(tenant, item, dispatch, job, pod.name, final=final)
            if read is None:
                return None
            kept += read
        return kept

    def _read_pod(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        job: str,
        pod: str,
        *,
        final: bool,
        into: dict[str, Cursor] | None = None,
        answered: set[str] | None = None,
    ) -> int | None:
        """Keep what the containers of the Job's pod `pod` printed since their cursors (kept by
        pod: `job/pod`); None: the pod is gone. `into` is given, by container, the cursor of
        the last line read (whether the kept log took it or not); `answered`, the containers
        whose log was read."""
        key = f"{job}/{pod}"
        settled = self._settle(tenant, item, dispatch, key)
        cursors = self._logs.cursors(tenant, item, dispatch, key)
        now = time.time()  # the pod's clock is a real one: so is this
        since = {
            step: math.ceil(now - at.timestamp()) + OVERLAP for step, (at, _) in cursors.items()
        }
        read = self._jobs.logs(job, since, READ_CAP, pod=pod)
        if read is None:
            return None
        kept = settled
        if answered is not None:
            answered |= set(read)
        taken: list[tuple[str, Cursor | None, list[PendingLine], Cursor]] = []
        # Every container's read durable first, before any keep that may fail: a keep that
        # fails leaves each read pending for the next attempt, which keeps it whether or not
        # the pod can be read then.
        for step, text in read.items():
            was = cursors.get(step)
            lines, cursor, held = take_placed(text, was, final=final, mask=self._mask)
            if cursor is not None and into is not None:
                into[step] = cursor
            if lines or held:
                self._logs.pend(tenant, item, dispatch, key, step, was, lines, held)
            if cursor is not None:
                taken.append((step, was, lines, cursor))
        for step, was, lines, cursor in taken:
            kept += self._logs.keep(tenant, item, dispatch, key, step, was, lines, cursor)
        # A keep refused (another collector moved the cursor, or an older one sealed the log):
        # kept from the cursor as it is now.
        kept += self._settle(tenant, item, dispatch, key)
        return kept
