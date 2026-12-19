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

from sortyard.kernel.store import WORKER_OWNERS, Cursor, JobLogs
from sortyard.lane.jobs import RUNNING, Jobs, JobsError, JobStatus, PodResult, proven_gap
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
    pieces = text.split("\n")
    tail = pieces.pop()  # "" after a last newline; else a line not ended yet
    if tail and final:
        pieces.append(tail)
    at_was, seen = was if was is not None else (None, 0)
    fresh: list[Line] = []
    passed = 0  # lines read again at the cursor's time
    last = at_was
    for piece in pieces:
        at, said = stamped(piece)
        at = at or last or datetime.now(UTC)
        last = at
        if at_was is not None and (at < at_was or (at == at_was and passed < seen)):
            passed += at == at_was
            continue
        fresh.append((at, said))
    kept = fresh if final else fresh[: _held_from(fresh)]
    if not kept:
        return [], None
    end = kept[-1][0]
    count = sum(1 for at, _ in kept if at == end) + (seen if end == at_was else 0)
    out: list[Line] = []
    for group in _records(kept):
        block = mask("\n".join(said for _, said in group))
        parts = block.split("\n")
        if len(parts) == len(group):
            out += [(at, part) for (at, _), part in zip(group, parts, strict=True)]
        else:
            out.append((group[0][0], block))  # a credential spanned its lines: one record
    return out, (end, count)


def _records(lines: Sequence[Line]) -> list[Sequence[Line]]:
    """The lines in the runs the redaction masks as one: a name with its value on the next line,
    a private key from its BEGIN line to its END line (either leading into the other); every
    other line alone."""
    runs: list[Sequence[Line]] = []
    start = 0
    while start < len(lines):
        stop = start + 1
        while stop < len(lines) and (
            _OPEN_VALUE.search(lines[stop - 1][1])
            or _open_key("\n".join(text for _, text in lines[start:stop]))
        ):
            stop += 1
        runs.append(lines[start:stop])
        start = stop
    return runs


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

    def collect(self, tenant: str, item: str, dispatch: int, *, stay_open: bool) -> int:
        """Read on the dispatch's log; end it once its stay has closed. Lines kept."""
        state = self._logs.state(tenant, item, dispatch)
        if state.done:
            return 0
        kept, lost, running = 0, False, False
        for name in self._chain(tenant, item, dispatch):
            if name in state.drained:
                continue
            status = self._results(name)
            # Ended only once its controller makes no pod (its condition) and every pod's every
            # container has ended, read fresh now (`JobStatus.final`): a container still running
            # prints on, whatever the Job's condition says.
            ended = status is None or (status.phase != RUNNING and status.final)
            running = running or not ended
            unread: set[str] = set()
            # An ended Job's read is unbounded, to end-of-file: only such a read takes a last
            # line its container never ended (`_read_pod`), so a cap that cut a line never
            # advances the cursor past it, and nothing after it is left unread when it drains.
            read = self._read(
                tenant,
                item,
                dispatch,
                name,
                status,
                final=ended,
                unread=unread,
                limit=0 if ended else None,
            )
            if read is None:
                lost = lost or ended  # its pod is gone: its last lines cannot be read
                continue
            kept += read
            if ended and unread:
                # A container that ran and whose log no read answered: still to collect (R4),
                # so the log stays open to take it when it reads again; never drained, never
                # sealed on its absence while the Job is there.
                running = True
                continue
            if ended:
                if status is not None and self._audit is not None:
                    self._audit(tenant, item, name)  # raises: not marked, read again
                self._logs.drained(tenant, item, dispatch, name)
        if not stay_open and not running:  # a Job that outlived its stay is read until it ends
            drained = self._logs.state(tenant, item, dispatch).drained
            # Whole once each Job that is still there, and at least one, was read to its end.
            # A source gap recorded for it (R4's exception) is never a whole log: it ends
            # incomplete, the gap kept as its own record.
            whole = (
                not lost
                and bool(drained)
                and set(self._chain(tenant, item, dispatch)) <= {*drained}
                and not self._gapped(tenant, item, dispatch)
            )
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
        gaps: list[tuple[str, str, str, str]] = []
        for pod in pods:
            reached: dict[str, Cursor] = {}
            answered: set[str] = set()
            read = self._read_pod(
                tenant,
                item,
                dispatch,
                job,
                pod.name,
                final=True,
                into=reached,
                answered=answered,
                limit=0,  # unbounded, to end-of-file: no readable tail is left unread (R4)
            )
            if read is None or not self._kept_to(tenant, item, dispatch, job, pod.name, reached):
                return False
            # Every container that ran (each has ended, its result read) had its log read: one
            # whose read was refused (the kubelet could not give it) is not collected, unless
            # its bytes are provably gone at the source (R4's source gap: `_source_gap`).
            for container in sorted((set(pod.messages) | set(pod.exits)) - answered):
                found = self._source_gap(tenant, item, dispatch, job, pod, container)
                if found is None:
                    return False
                gaps.append((pod.uid or pod.name, container, *found))
        # Each gap recorded, durably and apart from the cap's flag, before the Job may go. A
        # Job with one is not marked drained: its log, once the Job is gone, ends incomplete.
        for uid, container, reason, evidence in gaps:
            self._logs.source_gap(tenant, item, dispatch, job, uid, container, reason, evidence)
        if gaps:
            return True
        # Read to its end now: marked, so the collector, finding the Job gone, ends its log
        # whole rather than incomplete.
        self._logs.drained(tenant, item, dispatch, job)
        return True

    def _gapped(self, tenant: str, item: str, dispatch: int) -> bool:
        """Whether a source gap is recorded for the dispatch (`final_read`)."""
        gaps = getattr(self._logs, "source_gaps", None)
        if gaps is None:
            return False
        return any(gap.get("dispatch") == dispatch for gap in gaps(tenant, item))

    def _source_gap(
        self, tenant: str, item: str, dispatch: int, job: str, pod: PodResult, container: str
    ) -> tuple[str, str] | None:
        """Why the ended container's log, which no read answered, can never be collected (R4):
        a fresh read now answers that it no longer exists at the source (`Jobs.log_gone`), and
        that answer is proof for this container (`proven_gap`: its own log file missing, or
        unretrievable with a kill its own terminated state shows). The reason and the evidence
        read; None when the fresh read gives bytes (still readable: never a gap; what it read is
        kept now, while it is there, and the Job is kept to be read again on the next look), is
        refused for any other reason, or proves nothing."""
        gone = getattr(self._jobs, "log_gone", None)
        said = gone(pod.name, container) if gone is not None else None
        if said is None:
            return None
        if not said[0]:
            # Readable: its bytes go into collection now (the read was unbounded, to its end),
            # so a log that disappears before the next look loses none of what was read here.
            key = f"{job}/{pod.name}"
            was = self._logs.cursors(tenant, item, dispatch, key).get(container)
            self._keep_read(tenant, item, dispatch, key, container, said[1], was, True)
            return None
        reasons = getattr(pod, "reasons", {})
        reason = proven_gap(said[1], container, reasons, pod.exits)
        if reason is None:
            return None
        why = reasons.get(container, "")
        code = pod.exits.get(container)
        return reason, f"{said[1]}; terminated: reason {why or 'none'}, exit code {code}"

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
        if not reached:
            return True
        state = self._logs.state(tenant, item, dispatch)
        if state.truncated or not state.kept:
            return True
        cursors = self._logs.cursors(tenant, item, dispatch, f"{job}/{pod}")
        return all(step in cursors and cursors[step] >= cursor for step, cursor in reached.items())

    def _read(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        job: str,
        status: JobStatus | None,
        *,
        final: bool,
        unread: set[str] | None = None,
        limit: int | None = None,
    ) -> int | None:
        """Keep what every pod of the Job printed since their cursors; None: no pod, or one
        whose log could not be read (gone). `unread` is given each container (`pod/name`) that
        ended, its result read, and whose log no read answered."""
        pods = tuple(getattr(status, "pods", ()) or ()) if status is not None else ()
        if not pods:
            return None
        kept = 0
        for pod in pods:
            answered: set[str] = set()
            read = self._read_pod(
                tenant, item, dispatch, job, pod.name, final=final, answered=answered, limit=limit
            )
            if read is None:
                return None
            kept += read
            if unread is not None:
                ran = set(getattr(pod, "messages", {}) or {}) | set(getattr(pod, "exits", {}) or {})
                unread |= {f"{pod.name}/{c}" for c in ran - answered}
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
        limit: int | None = None,
    ) -> int | None:
        """Keep what the containers of the Job's pod `pod` printed since their cursors (kept by
        pod: `job/pod`); None: the pod is gone. `into` is given, by container, the cursor of
        the last line read (whether the kept log took it or not); `answered`, the containers
        whose log was read."""
        key = f"{job}/{pod}"
        cursors = self._logs.cursors(tenant, item, dispatch, key)
        now = time.time()  # the pod's clock is a real one: so is this
        since = {
            step: math.ceil(now - at.timestamp()) + OVERLAP for step, (at, _) in cursors.items()
        }
        read = self._jobs.logs(job, since, READ_CAP if limit is None else limit, pod=pod)
        if read is None:
            return None
        kept = 0
        if answered is not None:
            answered |= set(read)
        # Only a read to end-of-file (unbounded) of an ended container is final: one cut at a
        # byte cap may end inside a line, which is held back, never kept as if whole (R4).
        final = final and limit == 0
        for step, text in read.items():
            was = cursors.get(step)
            got, cursor = self._keep_read(tenant, item, dispatch, key, step, text, was, final)
            if cursor is not None and into is not None:
                into[step] = cursor
            kept += got
        return kept

    def _keep_read(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        key: str,
        step: str,
        text: str,
        was: Cursor | None,
        final: bool,
    ) -> tuple[int, Cursor | None]:
        """Keep what one read of the container `step` gave past its kept cursor `was`: how many
        lines were kept, and the cursor of the last line read (None: nothing new). A keep the
        store refuses because another collector moved the cursor since `was` was read (it kept
        a prefix, say) is not the end of it (R4): the cursor is read again and the bytes already
        read are kept from there, until the kept cursor reaches their end. A log that ended
        (sealed by an older collector during a refused read) takes them too (`JobLogs.keep`
        opens it again). Only the cap stops it (what is past it is not kept by design); any
        other refusal that leaves the cursor short of their end raises `JobsError`: those bytes
        are not collected, so no look may release the Job on them."""
        lines, end = take(text, was, final=final, mask=self._mask)
        cursor = end
        while cursor is not None:
            got = self._logs.keep(tenant, item, dispatch, key, step, was, lines, cursor)
            if got:
                return got, end
            now = self._logs.cursors(tenant, item, dispatch, key).get(step)
            if now == was:  # refused, the cursor unmoved
                state = self._logs.state(tenant, item, dispatch)
                if state.truncated or not state.kept:
                    break  # cut at its cap (or no log kept at all): not kept, by design
                raise JobsError(f"the kept log of {key}/{step} refused the lines read: not kept")
            if now is not None and end is not None and now >= end:
                return 0, end  # another collector kept them all
            was = now
            lines, cursor = take(text, was, final=final, mask=self._mask)
        return 0, end
