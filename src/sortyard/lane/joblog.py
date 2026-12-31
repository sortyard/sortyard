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
  read to its end after it ended (`drained`: every container's log read, none refused, and each
  line kept); when a Job or its pod is gone before that, it ends
  `incomplete`, which getItemLog says, so a reader never waits on lines that cannot come.

What is new in one read of a container is masked as one block with the one redaction (S1; the
kernel is handed it as `mask`), so a credential the redaction recognises across a newline is
masked whole. Lines that may start one whose rest is not printed yet (an open private key, an
assignment whose value is on the next line) and a line not ended yet are held back, unkept, until
the next read gives their rest; the cursor is the last line kept, so a collector that restarts
reads them again from the pod and keeps no state of its own. Held lines are bounded
(`HOLD_LINES`, `HOLD_BYTES`): past that, and once the Job has ended, everything is masked and
kept. A dispatch keeps at most `LOG_CAP` bytes (sortyard.kernel.store), then one marker line.

A whole result the push container prints on its full-result line (FULL_MARKER, named by its
digest in the pod's own termination message when the message could not carry it) is kept
apart, in the dispatch's own row by the pod that named it (`JobLogs.keep_result`), read from
the pod's start once it has ended and before the cap is applied: so it is read whole however
much the Job printed before it (sy-whole-result-kept-apart). A pod whose line does not match
is kept as unavailable (a person decides, R9), and so is one whose push log still reads empty
`EMPTY_SECONDS` after its push container ended (a read that fails is never an empty one, and is
tried again). A Job is not collected (`final_read`) until its
pods' results are kept. A reader asks for it by the Job and the digest it was told
(`whole_result`).

A read asks for up to `READ_CAP` bytes, well past that cap, from a little before the last kept
line (`OVERLAP` seconds: the pod's clock and ours may differ, and what is read twice is passed
over by its time and count), so a burst never pins the read to a prefix it already kept. Any
failure is logged and that log is read again next pass; it ends only on a read that succeeded.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sortyard.kernel.store import WORKER_OWNERS, Cursor, JobLogs
from sortyard.lane.jobs import RESULT_CONTAINER, RUNNING, Jobs, JobStatus, PodResult, result_line
from sortyard.lane.worker import FAILOVERS, FULL_MARKER, full_bodies, item_label, job_name

log = logging.getLogger("sortyard.lane.joblog")

READ_CAP, OVERLAP = 16 * 1024 * 1024, 2
HOLD_LINES, HOLD_BYTES = 64, 16 * 1024
PASS_SECONDS = 10.0
# How long after its container ended a log that reads empty is read again, before the result its
# termination message names is kept as unavailable (lead decision 2026-12-23).
EMPTY_SECONDS = 15 * 60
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
            if state.truncated:  # cut at its cap: each Job's whole result is still kept apart
                self._results_past_cap(tenant, item, dispatch, state.drained)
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
            seen: dict[str, list[str]] = {}
            short: list[str] = []
            read = self._read(
                tenant, item, dispatch, name, status, final=ended, seen=seen, short=short
            )
            # A whole result any read saw is kept the moment it is seen, before anything else
            # this read found (a pod gone, a log refused) can send it round again.
            self._keep_seen(tenant, item, dispatch, name, status, seen)
            if read is None:
                lost = lost or ended  # its pod is gone: its last lines cannot be read
                continue
            kept += read
            if ended and not self._keep_job_results(tenant, item, dispatch, name, status, seen):
                running = True  # its whole result is not kept yet: not collected, read again
                continue
            if ended and short:
                # A container's log was refused, or a line of it not kept: the log stays open
                # for it, and the Job is not marked read to its end (R4).
                running = True
                continue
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
            self._logs.end(tenant, item, dispatch, incomplete=not whole)
        return kept

    def read_so_far(self, tenant: str, item: str, dispatch: int, job: str) -> bool:
        """Before the running Job is ended early (`sortyard.lane.replaced`): what each container
        of its every pod printed until now is read into the kept log. At its deadline Kubernetes
        marks the pod for deletion, and the kubelet may then remove its containers' logs as
        soon as they have ended, though the pod itself is held (`COLLECT_FINALIZER`). Opens the
        dispatch's log, whichever owner's its stay was, so each pass reads on from here to the
        Job's end. Whether all of it was read and kept (as `final_read`, but for the last lines
        held back until their rest is printed): False when a container that started did not
        have its log read."""
        self._logs.open(tenant, item, dispatch)
        status = self._results(job)
        if status is None:
            return False
        for pod in status.pods:  # none: nothing was printed
            reached: dict[str, Cursor] = {}
            answered: set[str] = set()
            seen: list[str] = []
            read = self._read_pod(
                tenant,
                item,
                dispatch,
                job,
                pod.name,
                final=False,
                into=reached,
                answered=answered,
                seen=seen,
            )
            self._keep_seen(tenant, item, dispatch, job, status, {pod.name: seen})
            if (
                read is None
                or not (pod.final or set(status.live) <= answered)
                or not self._read_whole(tenant, item, dispatch, job, pod, answered, reached)
            ):
                return False
        return True

    def read_on(self, tenant: str, item: str, dispatch: int) -> bool:
        """Read on the dispatch's log now, between passes. Whether that is all: each of its Jobs
        still there was read to its end, or its log takes no more."""
        self.collect(tenant, item, dispatch, stay_open=True)  # a pass ends the log
        state = self._logs.state(tenant, item, dispatch)
        return state.done or set(self._chain(tenant, item, dispatch)) <= {*state.drained}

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
            seen: list[str] = []
            read = self._read_pod(
                tenant,
                item,
                dispatch,
                job,
                pod.name,
                final=True,
                into=reached,
                answered=answered,
                seen=seen,
            )
            # Kept the moment this read saw it, before any other container's log is checked:
            # a later read that no longer sees it (or sees only the summary) never loses it.
            self._keep_seen(tenant, item, dispatch, job, status, {pod.name: seen})
            if read is None or not self._read_whole(
                tenant, item, dispatch, job, pod, answered, reached
            ):
                return False
            # Its whole result, by the digest its own termination message names, is kept apart
            # from the log (or recorded unavailable): one the row refused is not collected.
            if not self._keep_pod_result(tenant, item, dispatch, job, pod, seen):
                return False
        # Read to its end now: marked, so the collector, finding the Job gone, ends its log
        # whole rather than incomplete.
        self._logs.drained(tenant, item, dispatch, job)
        return True

    def _read_whole(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        job: str,
        pod: PodResult,
        answered: set[str],
        reached: Mapping[str, Cursor],
    ) -> bool:
        """Whether one read of the ended pod `pod` (`_read_pod`: `answered`, `reached`) is all
        of its log: what both `collect` and `final_read` ask before the Job is marked read to
        its end. Every container that ran (each has ended, its result read) had its log read,
        none refused (the kubelet could not give it), and every line read is in the kept log."""
        return set(pod.messages) | set(pod.exits) <= answered and self._kept_to(
            tenant, item, dispatch, job, pod.name, reached
        )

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
        seen: dict[str, list[str]],
        short: list[str],
    ) -> int | None:
        """Keep what every pod of the Job printed since their cursors; None: no pod, or one
        whose log could not be read (gone). `seen` is given, by pod, the whole results its push
        container's full-result lines in this read carry (`_read_pod`); `short`, the pods this
        read is not the whole log of (`_read_whole`)."""
        pods = tuple(getattr(status, "pods", ()) or ()) if status is not None else ()
        if not pods:
            return None
        kept = 0
        for pod in pods:
            reached: dict[str, Cursor] = {}
            answered: set[str] = set()
            read = self._read_pod(
                tenant,
                item,
                dispatch,
                job,
                pod.name,
                final=final,
                into=reached,
                answered=answered,
                seen=seen.setdefault(pod.name, []),
            )
            if read is None:
                return None
            kept += read
            if not self._read_whole(tenant, item, dispatch, job, pod, answered, reached):
                short.append(pod.name)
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
        seen: list[str] | None = None,
    ) -> int | None:
        """Keep what the containers of the Job's pod `pod` printed since their cursors (kept by
        pod: `job/pod`); None: the pod is gone. `into` is given, by container, the cursor of
        the last line read (whether the kept log took it or not); `answered`, the containers
        whose log was read; `seen`, the whole results on the full-result lines its push
        container printed in this read, whether the kept log took them or it was at its cap
        (`_keep_pod_result` keeps the one the pod named)."""
        key = f"{job}/{pod}"
        cursors = self._logs.cursors(tenant, item, dispatch, key)
        now = time.time()  # the pod's clock is a real one: so is this
        since = {
            step: math.ceil(now - at.timestamp()) + OVERLAP for step, (at, _) in cursors.items()
        }
        read = self._jobs.logs(job, since, READ_CAP, pod=pod)
        if read is None:
            return None
        kept = 0
        if answered is not None:
            answered |= set(read)
        if seen is not None and RESULT_CONTAINER in read:
            seen += _printed_bodies(read[RESULT_CONTAINER])
        for step, text in read.items():
            was = cursors.get(step)
            lines, cursor = take(text, was, final=final, mask=self._mask)
            if cursor is not None and into is not None:
                into[step] = cursor
            if cursor is not None:
                kept += self._logs.keep(tenant, item, dispatch, key, step, was, lines, cursor)
        return kept

    def _keep_pod_result(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        job: str,
        pod: PodResult,
        seen: Sequence[str] = (),
    ) -> bool:
        """Keep apart, before the log's cap is applied, the whole result the ended pod `pod` of
        the Job `job` named in its own termination message (`full`: its sha256): the first
        whose digest is the one named of the full-result lines this pod's push container
        printed in the read just made (`seen`), then of those read again from the pod's start,
        then, only when this pod's own push log shows no full-result line at all and nothing
        is kept for it yet, of those the dispatch's kept log holds (a dispatch kept before
        0056). Only when none of them matches, and the pod's push log was read and printed
        something, or read empty `EMPTY_SECONDS` or more after its container ended
        (`_ended_long_ago`), is it kept as unavailable (a person decides, R9): an empty read
        before that, or a failed or refused one at any time, is no evidence, so the Job is kept
        and read again. Kept by the pod, so the record says which pod named it. Whether it is
        kept (also: the pod names none): False when its log cannot be read or the dispatch's row
        refuses it, so the Job is not collected and is kept (R4)."""
        named = named_digest(pod.messages.get(RESULT_CONTAINER, ""))
        if named is None:
            return True
        source = f"{job}/{pod.name}"
        prior = self._logs.kept_result(tenant, item, dispatch, source)
        if prior == named:
            got, body = self._logs.result(tenant, item, dispatch, job, named)
            if got and body is not None:
                return True
        body = _matching(seen, named)
        read: Mapping[str, str] | None = None
        # Whether this pod's own push log shows a full-result line: one that does not match
        # the digest its own termination message names is that pod's answer (unavailable, a
        # person decides, R9), never made good by a line another pod printed.
        own = bool(seen)
        if body is None:
            read = self._jobs.logs(job, {}, READ_CAP, pod=pod.name)
            if read is not None:
                text = read.get(RESULT_CONTAINER, "")
                body = _matching(_printed_bodies(text), named)
                own = own or _prints_full(text)
        if body is None and not own and prior is None:
            # Only a pod whose own log shows no full-result line now (a dispatch kept before
            # 0056, its pod's line read back no more) and that has no record kept yet is looked
            # for in the dispatch's kept log, whose lines say no pod: one kept unavailable is
            # made good only by its own line, never by a line another pod printed.
            logged = self._logs.printed(tenant, item, dispatch, RESULT_CONTAINER, FULL_MARKER)
            body = _matching(full_bodies((RESULT_CONTAINER, text) for text in logged), named)
        if body is None:
            if read is None or RESULT_CONTAINER not in read:
                return False  # its push log was not read now (gone, refused): no evidence
            if not read[RESULT_CONTAINER].strip() and not _ended_long_ago(pod):
                return False  # it reads empty: read again until `EMPTY_SECONDS` after its end
        if self._logs.keep_result(tenant, item, dispatch, source, named, body):
            return True
        log.warning(
            "the whole result of %s (pod %s) could not be kept apart: the Job is kept",
            job,
            pod.name,
        )
        return False

    def _keep_seen(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        job: str,
        status: JobStatus | None,
        seen: Mapping[str, Sequence[str]],
    ) -> None:
        """Keep apart, now, each whole result a read just saw (`seen`, by pod) whose digest is
        the one its pod's termination message names, and `JobLogs.keep_result` never writes
        over a kept body. A pod whose push message names a digest has its push container ended,
        its log whole: one whose own lines this read saw match none of it is kept now as
        `_keep_pod_result` keeps it, on a whole read from its start (unavailable when its own
        log shows no matching line), whether or not the pod is final, so no line another pod
        printed is ever taken for it before it is (R9). A row that refuses it, or a read that
        fails, is passed over: `_keep_pod_result` finds it unkept, so the Job is not collected
        (R4)."""
        pods = tuple(getattr(status, "pods", ()) or ()) if status is not None else ()
        for pod in pods:
            bodies = seen.get(pod.name) or ()
            named = named_digest(getattr(pod, "messages", {}).get(RESULT_CONTAINER, ""))
            if named is None:
                continue
            body = _matching(bodies, named) if bodies else None
            if body is not None:
                self._logs.keep_result(tenant, item, dispatch, f"{job}/{pod.name}", named, body)
            else:
                try:
                    self._keep_pod_result(tenant, item, dispatch, job, pod, bodies)
                except Exception as error:  # read again by the next pass
                    log.warning(
                        "the whole result of %s (pod %s) was not kept now: %s",
                        job,
                        pod.name,
                        type(error).__name__,
                    )

    def _keep_job_results(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        job: str,
        status: JobStatus | None,
        seen: Mapping[str, Sequence[str]] | None = None,
    ) -> bool:
        """`_keep_pod_result` for each ended pod of the Job `status` reads, given what its
        last read saw (`seen`, by pod). Whether each was."""
        pods = tuple(getattr(status, "pods", ()) or ()) if status is not None else ()
        whole = True
        failed: Exception | None = None
        for pod in pods:
            if getattr(pod, "final", False):
                bodies = (seen or {}).get(pod.name, ())
                try:  # one pod that cannot be read now never keeps its siblings' unkept
                    kept = self._keep_pod_result(tenant, item, dispatch, job, pod, bodies)
                except Exception as error:
                    kept, failed = False, failed or error
                whole = kept and whole
        if failed is not None:
            raise failed
        return whole

    def _results_past_cap(
        self, tenant: str, item: str, dispatch: int, drained: Sequence[str]
    ) -> None:
        """A log cut at its cap keeps no more lines, but each Job of it that has ended since
        (and was not read to its end yet) has its whole results kept apart
        (`_keep_job_results`), is audited, and is then marked read to its end: nothing else it
        printed is kept, by design."""
        for name in self._chain(tenant, item, dispatch):
            if name in drained:
                continue
            status = self._results(name)
            if status is None or status.phase == RUNNING or not status.final:
                continue  # still printing: its result line comes at its end
            if self._keep_job_results(tenant, item, dispatch, name, status):
                if self._audit is not None:  # as `collect` does: audited, then marked (R4)
                    self._audit(tenant, item, name)  # raises: not marked, read again
                self._logs.drained(tenant, item, dispatch, name)

    def whole_result(
        self, tenant: str, item: str, dispatch: int, job: str, digest: str
    ) -> str | None:
        """The whole result of the Job `job` whose sha256 is `digest`, verified, as kept apart
        from its log; read from the Job's pods first when nothing is kept for it yet. None: no
        pod of the Job named that digest and printed its line (never part of a result; a person
        decides, R9). The kept result is read first: a pod log that cannot be read now never
        hides one already kept; a Job none of whose pods kept it is read again (a sibling pod
        not kept yet, or one kept unavailable whose line can be read now)."""
        body = self._logs.result(tenant, item, dispatch, job, digest)[1]
        if body is not None:
            return body
        self._logs.open(tenant, item, dispatch)
        try:
            self._keep_job_results(tenant, item, dispatch, job, self._results(job))
        except Exception:
            # A pod (or the listing) that could not be read now: one kept before it failed is
            # the result, verified; only with none kept does the failure stand.
            body = self._logs.result(tenant, item, dispatch, job, digest)[1]
            if body is not None:
                return body
            raise
        return self._logs.result(tenant, item, dispatch, job, digest)[1]


def _printed_bodies(text: str) -> list[str]:
    """The whole results on the full-result lines of a push container's log `text`."""
    return full_bodies((RESULT_CONTAINER, stamped(piece)[1]) for piece in text.split("\n") if piece)


def _prints_full(text: str) -> bool:
    """Whether a push container's log `text` has a full-result line, decodable or not."""
    return any(stamped(piece)[1].startswith(FULL_MARKER) for piece in text.split("\n"))


def _ended_long_ago(pod: PodResult) -> bool:
    """Whether the pod's push container ended `EMPTY_SECONDS` or more ago, by its `finishedAt`.
    False when that is no time it can have ended: none, or the epoch (or Go's zero time), which
    a runtime that lost the container's end reports."""
    try:
        at = datetime.fromisoformat(pod.ended.get(RESULT_CONTAINER, ""))
    except ValueError:
        return False
    if at.tzinfo is None or at.year <= 1970:
        return False
    return time.time() - at.timestamp() >= EMPTY_SECONDS


def _matching(bodies: Iterable[str], digest: str) -> str | None:
    """The first of `bodies` whose sha256 is `digest`."""
    return next((b for b in bodies if hashlib.sha256(b.encode()).hexdigest() == digest), None)


def named_digest(message: str) -> str | None:
    """The sha256 of the whole result a push container's termination message names (`full`),
    or None when it names none."""
    try:
        said = json.loads(result_line(message))
    except ValueError:
        return None
    full = said.get("full") if isinstance(said, Mapping) else None
    digest = full.get("sha256") if isinstance(full, Mapping) else None
    return digest if isinstance(digest, str) else None
