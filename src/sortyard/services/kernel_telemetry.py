"""What the kernel service exports (SY-DEC-036 item 13): its metrics and the spans of each stay.

Not kernel (SY-DEC-010): the kernel's own packages stay as they are, and the service wraps what
it hands the engine and the observer, so every series is a projection of what the kernel
records anyway.

Metrics (`sortyard.telemetry`, Prometheus text at `/metrics`), labelled by project and lane:

  sortyard_item_transitions_total{project,lane,from_state,state,cause}
      every recorded transition, counted once: counted when the ledger holds it (its run row),
      whether or not the record step then failed (a withdrawal's Job cleanup), and claimed in
      the database (`sortyard.transition_counted`) in the transaction that reads that row, so
      a retried or overlapping step, in this process or a restarted one, counts nothing more
      (one whose process stops between the claim and the count is not counted). Its labels,
      its time in state and its span are the committed run row's (and the row before it),
      never the attempt's payload: of overlapping attempts at one sequence, the one counted is
      the one the ledger holds, whichever attempt claimed it;
  sortyard_item_state_seconds{project,lane,state}
      time in state: how long the item stayed in the state it left, observed at the transition;
  sortyard_owner_calls_total{project,lane,state,owner,result}
      the operations: each owner call (`answered` with an outcome, `open` without one, or
      `error`); looks of the observer are the same calls and count as owner `look:<owner>`;
  sortyard_dispatches_total{project,lane,stage}
      worker Jobs launched (stage: the state the item was dispatched in), once per Job: a
      launch that created the Job and then failed counts when its retry completes it;
  sortyard_job_outcomes_total{project,lane,stage,outcome,reason}
      each worker Job seen to end, once: `succeeded` or `failed`, with the reason the cluster
      gave (`DeadlineExceeded`, `BackoffLimitExceeded`, ...). A dispatch's or an item's
      cleanup counts each Job its listing shows ended from that listing's own conditions,
      before deleting it, and every Job is read as the kernel deletes it, so one that ended
      unobserved (its stay timed out first) is counted too (the delete waits at most
      `READ_SECONDS` for that read, and never for one that fails);
      and every Job launched and not yet seen to end is read again at most every
      `SWEEP_SECONDS`, on a thread of its own started after an owner call or a look (which
      never waits on it), so one the cluster removes itself (`ttlSecondsAfterFinished`) before
      any delete is counted before it goes.

An owner call's or a look's counts (its own, its dispatches, the Jobs it saw end) are labelled
on a thread of their own after it returns: the call never waits on a label's database read.

These counts are the process's own (as every Prometheus counter is): a step another process
ran before this one started is counted by that one, and a transition claimed by it is not
counted again here.

Spans (OTLP, when a collector is configured): one per stay, from entering a state to leaving
it, all of an item's stays in one trace whose id is fixed by the tenant and the item.
"""

from __future__ import annotations

import contextvars
import functools
import logging
import queue
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sortyard.kernel.item import Owner, Payload, Record
from sortyard.kernel.observer import Look
from sortyard.kernel.store import Conn
from sortyard.lane.jobs import RUNNING, JobStatus, job_phase
from sortyard.lane.jobs import Jobs as JobsPort
from sortyard.lane.runtime import Runtime
from sortyard.lane.worker import item_label
from sortyard.telemetry import STATE_BUCKETS, Registry, Tracer, span_id, trace_id

log = logging.getLogger(__name__)

UNKNOWN = "unknown"
SERVICE = "sortyard-kernel"
_REMEMBERED = 10_000  # dispatches and job ends counted, kept to count each once
READ_SECONDS = 2.0  # the longest a Job's delete waits for the read that counts its end
SWEEP_SECONDS = 60.0  # how often the Jobs launched and not yet seen to end are read again
_READERS = 4  # the threads one cleanup reads its Jobs on
_READERS_ALL = 16  # the threads every cleanup at once reads Jobs on; past it, Jobs go unread
_READER_SLOTS = threading.BoundedSemaphore(_READERS_ALL)
_DELETERS_ALL = 16  # the threads every cleanup at once deletes put-back Secrets on
_DELETER_SLOTS = threading.BoundedSemaphore(_DELETERS_ALL)
_BACKLOG = 10_000  # counts waiting for their labels; one past it is dropped, never waited on
# A Job's name: sy-<item label>-<dispatch>, or -f<n> after it for a failover's.
_JOB_NAME = re.compile(r"sy-([0-9a-f]+)-([0-9]+)(?:-f[0-9]+)?")
_LANDED = (
    "SELECT r.state, r.from_state, r.cause, r.entered_at, p.entered_at"
    " FROM sortyard.item_run AS r"
    " LEFT JOIN sortyard.item_run AS p ON (p.workspace_id, p.item_id, p.sequence)"
    "   = (r.workspace_id, r.item_id, r.sequence - 1)"
    " WHERE r.workspace_id = %s AND r.item_id = %s AND r.sequence = %s"
)
# The transition claimed for counting: an item's transitions land in order, so the highest
# sequence counted is all that is kept. None comes back when it was claimed already.
_CLAIM = (
    "INSERT INTO sortyard.transition_counted AS c (workspace_id, item_id, sequence)"
    " VALUES (%s, %s, %s) ON CONFLICT (workspace_id, item_id)"
    " DO UPDATE SET sequence = EXCLUDED.sequence WHERE c.sequence < EXCLUDED.sequence"
    " RETURNING c.sequence"
)
_STAGE = (
    "SELECT state FROM sortyard.item_run WHERE workspace_id = %s AND item_id = %s"
    " AND dispatch = %s ORDER BY sequence LIMIT 1"
)

# The stay an owner or a look is answering, for the jobs port it calls.
_STAY: contextvars.ContextVar[Payload | None] = contextvars.ContextVar("stay", default=None)


@dataclass(frozen=True)
class Where:
    project: str
    lane: str


class KernelTelemetry:
    def __init__(
        self,
        registry: Registry | None = None,
        tracer: Tracer | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.registry = registry or Registry()
        self.tracer = tracer or Tracer(SERVICE, self.registry)
        r = self.registry
        self.transitions = r.counter(
            "sortyard_item_transitions_total",
            "Item state transitions recorded.",
            ("project", "lane", "from_state", "state", "cause"),
        )
        self.time_in_state = r.histogram(
            "sortyard_item_state_seconds",
            "Seconds an item stayed in a state, observed when it left it.",
            ("project", "lane", "state"),
            STATE_BUCKETS,
        )
        self.owner_calls = r.counter(
            "sortyard_owner_calls_total",
            "Owner calls and observer looks, by what they answered.",
            ("project", "lane", "state", "owner", "result"),
        )
        self.dispatches = r.counter(
            "sortyard_dispatches_total",
            "Worker Jobs created.",
            ("project", "lane", "stage"),
        )
        self.job_outcomes = r.counter(
            "sortyard_job_outcomes_total",
            "Worker Jobs seen to end, by outcome and the cluster's reason.",
            ("project", "lane", "stage", "outcome", "reason"),
        )
        self._where: dict[tuple[str, str], Where] = {}
        self._ended: OrderedDict[str, None] = OrderedDict()
        self._launched: OrderedDict[str, None] = OrderedDict()
        self._stages: OrderedDict[str, str] = OrderedDict()
        # The Jobs launched and not yet seen to end, with the stay that launched each.
        self._open: OrderedDict[str, Payload] = OrderedDict()
        self._counted_jobs: _CountedJobs | None = None
        self._clock, self._swept_at = clock, clock()
        self._sweeping = threading.Lock()
        self._sweeper: threading.Thread | None = None
        # Counts waiting for their labels (database reads), labelled on a thread of their own.
        self._backlog: queue.Queue[Callable[[], None]] = queue.Queue(maxsize=_BACKLOG)
        self._labeller: threading.Thread | None = None
        self._lock = threading.Lock()

    def _claim(self, seen: OrderedDict[Any, Any], key: Any, value: Any = None) -> bool:
        """True the first time `key` is claimed (of the last `_REMEMBERED`)."""
        with self._lock:
            if key in seen:
                return False
            seen[key] = value
            while len(seen) > _REMEMBERED:
                seen.popitem(last=False)
            return True

    # Labels.

    def where(self, connect: Callable[[], Conn], tenant: str, item: str) -> Where:
        """The item's project and lane (fixed at admission, so read once)."""
        key = (tenant, item)
        if (known := self._where.get(key)) is not None:
            return known
        with connect() as conn:
            row = conn.execute(
                "SELECT i.project_id, s.lane FROM sortyard.item AS i"
                " LEFT JOIN sortyard.item_spec AS s"
                "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
                " WHERE i.workspace_id = %s AND i.id = %s",
                (tenant, item),
            ).fetchone()
        if row is None:
            return Where(UNKNOWN, UNKNOWN)
        found = Where(str(row[0]), str(row[1] or UNKNOWN))
        with self._lock:
            self._where[key] = found
        return found

    # The wrappers.

    def instrument(self, runtime: Runtime, connect: Callable[[], Conn]) -> Runtime:
        owners = {name: self._owner(name, call, connect) for name, call in runtime.owners.items()}
        looks = {
            name: self._owner(f"look:{name}", look, connect) for name, look in runtime.looks.items()
        }
        record = self._record(runtime.record, connect)
        return replace(runtime, owners=owners, looks=looks, record=record)

    def _owner(self, name: str, call: Owner | Look, connect: Callable[[], Conn]) -> Owner | Look:
        @functools.wraps(call)
        def wrapped(stay: Payload) -> Payload | None:
            held: Payload = {**stay, "_connect": connect, "_ended": []}
            token = _STAY.set(held)
            result = "error"
            try:
                reply = call(stay)
                result = "open" if reply is None else "answered"
                return reply
            finally:
                _STAY.reset(token)
                ended, answered = self._claim_ended(held), result

                def count() -> None:
                    self._ended_after(held, ended)
                    self._count_call(name, stay, answered, connect)

                self._later(count)
                self._sweep_beside()

        return wrapped

    def _later(self, work: Callable[[], None]) -> None:
        """Run `work` (a count and the database reads of its labels) on the labelling thread:
        a call or look never waits on a label read, so a stalled lookup never holds the next
        look (one that deletes an ended Job's per-job Secret). When the backlog is full the
        count is dropped rather than waited for."""
        with self._lock:
            if self._labeller is None or not self._labeller.is_alive():
                self._labeller = threading.Thread(
                    target=self._label, name="telemetry-labels", daemon=True
                )
                self._labeller.start()
        try:
            self._backlog.put_nowait(work)
        except queue.Full:
            log.warning("telemetry backlog full: a count was dropped")

    def _label(self) -> None:
        while True:
            work = self._backlog.get()
            try:
                work()
            except Exception:  # telemetry never fails what it watches
                log.exception("telemetry labels")
            finally:
                self._backlog.task_done()

    def settled(self, timeout: float | None = None) -> bool:
        """Wait for every count waiting for its labels to be counted; True when none waits."""
        done = self._backlog.all_tasks_done
        with done:
            return done.wait_for(lambda: self._backlog.unfinished_tasks == 0, timeout)

    def _count_call(
        self, name: str, stay: Payload, result: str, connect: Callable[[], Conn]
    ) -> None:
        try:
            where = self.where(connect, str(stay["tenant"]), str(stay["item"]))
        except Exception:  # telemetry never fails the call it watches
            where = Where(UNKNOWN, UNKNOWN)
        self.owner_calls.inc(
            project=where.project,
            lane=where.lane,
            state=str(stay.get("state")),
            owner=name,
            result=result,
        )

    def _record(self, record: Record, connect: Callable[[], Conn]) -> Record:
        @functools.wraps(record)
        def wrapped(transition: Payload) -> None:
            # The cleanup of an item that ends deletes its Jobs: read them as of this item.
            held: Payload = {**transition, "_connect": connect, "_ended": []}
            token = _STAY.set(held)
            try:
                record(transition)
            finally:
                _STAY.reset(token)
                ended = self._claim_ended(held)
                # Labelled on the labelling thread: no later step waits on these reads.
                self._later(lambda: self._ended_after(held, ended))
                self._recorded_once(transition, connect)

        return wrapped

    def _recorded_once(self, transition: Payload, connect: Callable[[], Conn]) -> None:
        """Count the transition when the ledger holds it, as the ledger holds it, once: the run
        row is read and the transition claimed in one transaction, and counted after it commits.
        A row lock serializes overlapping claims, so of attempts at one sequence (retried,
        overlapping, or in a restarted kernel) exactly one finds it unclaimed."""
        tenant, item = str(transition["tenant"]), str(transition["item"])
        sequence = int(transition["sequence"])
        try:
            with connect() as conn:
                landed = conn.execute(_LANDED, (tenant, item, sequence)).fetchone()
                if landed is None:
                    return  # not recorded: the step failed first, and its retry counts it
                claimed = conn.execute(_CLAIM, (tenant, item, sequence)).fetchone()
            if claimed is None:
                return  # counted already
            state, left, cause, entered, since = landed
            row = {"state": state, "from_state": left, "cause": cause}
            # The attempt's own facts (its outcome, its default) only when it is the one held.
            ours = all(transition.get(key) == value for key, value in row.items())
            stored = {**(transition if ours else {}), "tenant": tenant, "item": item}
            stored |= {"sequence": sequence, **row, "entered_at": entered}
            self._transition(stored, since, self.where(connect, tenant, item))
        except Exception:  # telemetry never fails the step it watches
            log.exception("telemetry of %s %s", tenant, item)

    def _transition(self, transition: Payload, since: datetime | None, where: Where) -> None:
        left, cause = transition.get("from_state"), str(transition["cause"])
        self.transitions.inc(
            project=where.project,
            lane=where.lane,
            from_state=str(left or ""),
            state=str(transition["state"]),
            cause=cause,
        )
        if left is None or since is None:
            return
        entered = transition["entered_at"]
        if not isinstance(entered, datetime):
            entered = datetime.fromisoformat(str(entered))
        seconds = max(0.0, (entered - since).total_seconds())
        self.time_in_state.observe(seconds, project=where.project, lane=where.lane, state=left)
        tenant, item, sequence = transition["tenant"], transition["item"], transition["sequence"]
        self.tracer.span(
            f"stay {left}",
            trace=trace_id(str(tenant), str(item)),
            span=span_id(str(tenant), str(item), str(int(sequence) - 1)),
            start=since,
            end=entered,
            attributes={
                "sortyard.workspace": tenant,
                "sortyard.item": item,
                "sortyard.project": where.project,
                "sortyard.lane": where.lane,
                "sortyard.state": left,
                "sortyard.next_state": transition["state"],
                "sortyard.cause": cause,
                "sortyard.outcome": transition.get("outcome"),
                "sortyard.default": transition.get("default"),
            },
            error=cause in ("limit", "default"),
        )

    def jobs(self, jobs: JobsPort) -> JobsPort:
        self._counted_jobs = _CountedJobs(jobs, self)
        return self._counted_jobs

    def _sweep_beside(self) -> None:
        """Start the sweep, when it is due, on its own thread: a call never waits on it, so the
        next look or owner call (one that deletes an ended Job's per-job Secret) is not held
        behind the reads of every open Job. One sweep at a time."""
        if self._counted_jobs is None or self._clock() - self._swept_at < SWEEP_SECONDS:
            return
        with self._lock:
            if self._sweeper is not None and self._sweeper.is_alive():
                return
            self._sweeper = threading.Thread(target=self.sweep, name="job-sweep", daemon=True)
            self._sweeper.start()

    def swept(self, timeout: float | None = None) -> None:
        """Wait for the sweep running beside the calls, if any, to end."""
        with self._lock:
            sweeper = self._sweeper
        if sweeper is not None:
            sweeper.join(timeout)

    def sweep(self, force: bool = False) -> None:
        """Read again each Job launched and not yet seen to end (at most every SWEEP_SECONDS),
        so one that ends after its stay timed out is counted even when the cluster removes it
        (its `ttlSecondsAfterFinished`) before the kernel deletes it. One gone unread is
        forgotten. Telemetry never fails the call it follows."""
        counted = self._counted_jobs
        if counted is None or not self._sweeping.acquire(blocking=False):
            return
        try:
            if not force and self._clock() - self._swept_at < SWEEP_SECONDS:
                return
            self._swept_at = self._clock()
            with self._lock:
                pending = list(self._open.items())
            for name, stay in pending:
                token = _STAY.set(stay)
                try:
                    if counted.settle(name) == "gone":
                        with self._lock:
                            self._open.pop(name, None)
                finally:
                    _STAY.reset(token)
        except Exception:
            log.debug("sweep of the open Jobs", exc_info=True)
        finally:
            self._sweeping.release()

    def _job_labels(self, name: str, stay: Payload | None) -> tuple[Where, str]:
        """The project, lane and stage of the Job `name`: of the item whose stay or record step
        is running (`stay`), and the state of the stay that dispatched it."""
        if stay is None:
            return Where(UNKNOWN, UNKNOWN), UNKNOWN
        connect, tenant, item = stay["_connect"], str(stay["tenant"]), str(stay["item"])
        try:
            where = self.where(connect, tenant, item)
        except Exception:
            where = Where(UNKNOWN, UNKNOWN)
        with self._lock:
            stage = self._stages.get(name)
        if stage is not None:
            return where, stage
        named = _JOB_NAME.fullmatch(name)
        if named is not None and named.group(1) == item_label(tenant, item):
            try:
                with connect() as conn:
                    row = conn.execute(_STAGE, (tenant, item, int(named.group(2)))).fetchone()
                if row is not None:
                    return where, str(row[0])
            except Exception:
                log.debug("no stage for %s", name, exc_info=True)
        return where, str(stay.get("state") or UNKNOWN)

    def launched(self, name: str) -> None:
        if not self._claim(self._launched, name):
            return
        stay = _STAY.get()
        if stay is None:
            return
        stage = str(stay.get("state"))
        self._claim(self._stages, name, stage)
        self._claim(self._open, name, {k: v for k, v in stay.items() if k != "_ended"})

        def count() -> None:
            where, _ = self._job_labels(name, stay)
            self.dispatches.inc(project=where.project, lane=where.lane, stage=stage)

        self._later(count)  # its labels never hold the call that launched it

    def seen_ended(self, name: str, status: JobStatus) -> None:
        """The Job `name` was seen to end by the call that is running: counted once that call
        returns, so its labels (database reads) never come before what the call does next with
        the Job (its per-job Secret deleted at once). Outside such a call, counted now."""
        stay = _STAY.get()
        if stay is None or not isinstance(stay.get("_ended"), list):
            self.ended(name, status, stay)
        else:
            stay["_ended"].append((name, status))

    def _claim_ended(self, held: Payload) -> list[tuple[str, JobStatus]]:
        """The Jobs the call saw end, each claimed now (no label read): the ones to count."""
        return [(n, s) for n, s in held["_ended"] if self._ended_claim(n)]

    def _ended_after(self, held: Payload, ended: list[tuple[str, JobStatus]]) -> None:
        for name, status in ended:
            try:
                self._count_ended(name, status, held)
            except Exception:  # telemetry never fails the call it watches
                log.exception("telemetry of the Job %s", name)

    def _ended_claim(self, name: str) -> bool:
        with self._lock:
            self._open.pop(name, None)
        return self._claim(self._ended, name)

    def ended(self, name: str, status: JobStatus, stay: Payload | None = None) -> None:
        """Claim the Job `name` as ended now and count it on the labelling thread: its labels
        (database reads) never run on the thread that saw it end, so none holds what that
        thread does next (a Secret's delete, or a reader's slot a Secret's read waits for)."""
        if self._ended_claim(name):
            held = stay if stay is not None else _STAY.get()
            self._later(lambda: self._count_ended(name, status, held))

    def _count_ended(self, name: str, status: JobStatus, stay: Payload | None) -> None:
        where, stage = self._job_labels(name, stay)
        self.job_outcomes.inc(
            project=where.project,
            lane=where.lane,
            stage=stage,
            outcome=status.phase.lower(),
            reason=status.reason or UNKNOWN,
        )


class _Deletes:
    """Secret deletes started side by side: those started, those left to run inline, and how
    each started one came back, by its deadline."""

    def __init__(self, deadline: float, back: threading.Condition | None = None) -> None:
        self.deadline = deadline
        self.back = back or threading.Condition()
        self.done: dict[str, Exception | None] = {}
        self.started: list[str] = []
        self.inline: list[str] = []


def _owner(secret: str) -> str:
    """The item label of the Job a per-job Secret is named for ("" when the name is no Job's)."""
    named = _JOB_NAME.fullmatch(secret)
    return named.group(1) if named is not None else ""


class _CountedJobs:
    """The jobs port, counting each Job created and each Job seen to end."""

    def __init__(self, inner: JobsPort, telemetry: KernelTelemetry) -> None:
        self._inner, self._telemetry = inner, telemetry
        # Secrets whose delete failed once their Job was gone: no listing of Jobs finds them, so
        # the next cleanup (the failed one's retry) deletes them first.
        self._owed: set[str] = set()
        self._deleting: set[str] = set()  # Secrets whose delete runs on a thread now
        self._owing = threading.Lock()

    def launch(
        self, job: Mapping[str, Any], *, brief: Any, token: Callable[[], str], stamp: str
    ) -> bool:
        created = self._inner.launch(job, brief=brief, token=token, stamp=stamp)
        # Created by this call or by an earlier one that failed after creating it: counted
        # once by name, now that it is launched whole.
        self._telemetry.launched(str(job["metadata"]["name"]))
        return created

    def get(self, name: str) -> Mapping[str, Any] | None:
        return self._inner.get(name)

    def status(self, name: str) -> JobStatus | None:
        # Its labels are read after the caller's call returns: the worker deletes an ended Job's
        # per-job Secret right after this read, and no label read comes first.
        status = self._inner.status(name)
        if status is not None and status.phase != RUNNING:
            self._telemetry.seen_ended(name, status)
        return status

    def delete_secret(self, name: str) -> None:
        self._inner.delete_secret(name)

    def settle(self, name: str) -> str:
        """Read the Job `name`, counting it when it has ended: `running`, `ended`, `gone` (no
        such Job) or `unread`.

        Inside an owner call, a look or a record step, an ended Job is counted (its labels
        read) only after that call returns, so no label read comes before what the call does
        next. Telemetry never fails the call it watches."""
        verdict, status = self._read(name)
        if status is not None:
            self._telemetry.seen_ended(name, status)
        return verdict

    def _read(self, name: str) -> tuple[str, JobStatus | None]:
        """The Job `name` read: its verdict (as `settle` gives it) and, when it ended, how.

        Its full status reads its pods too; when that read fails, the Job's own conditions
        still say how it ended and why."""
        try:
            status = self._inner.status(name)
            if status is None:
                return "gone", None
            return ("running", None) if status.phase == RUNNING else ("ended", status)
        except Exception:
            log.debug("status of %s", name, exc_info=True)
        try:
            job = self._inner.get(name)
            if job is None:
                return "gone", None
            phase, reason = job_phase(job)
            if phase == RUNNING:
                return "running", None
            return "ended", JobStatus(phase, reason=reason)
        except Exception:
            log.debug("conditions of %s", name, exc_info=True)
            return "unread", None

    def _delete_read(self, names: list[str], *, secrets: bool = True, item: str = "") -> None:
        """Delete the Jobs `names`, each counted when it ended unobserved (its stay timed out
        before its end was seen).

        Every per-job secret's delete starts first, each on a thread of its own (within
        `_DELETERS_ALL`), side by side with the others and with the Jobs' reads, so no token's
        revocation waits on telemetry or on another's; each Job's delete waits for its own
        secret's (and no other's) until `READ_SECONDS` from the start, then goes all the same, its
        secret owed to the retry (and deleted with its owner Job by the cluster in any case), so
        a stalled Secret request keeps no Job (a cancelled worker) running. No secret request
        runs in the Jobs' delete loop at all: one with no thread, or whose first delete failed, is
        not tried again before its Job goes (its Job, with no thread, waits on no read either);
        its Job goes, and the secret, still there once every Job is gone, is deleted then, as a
        put-back one is (below). A launch's retry
        recreates the secret only while its Job stands (it puts back what a running Job lacks), so
        once the Jobs' deletes are done (failed ones too: the Job may be gone though its ConfigMap
        stayed) each of their secrets is deleted once more: each is read (its metadata only)
        and deleted only when it is there again, so no Secret is deleted twice, and one recreated
        while its Job stood, up to the moment it went, goes then. That read comes after every Job's
        delete, so no secret call (no read at all) holds any Job's delete, and the reads run side
        by side within `READ_SECONDS` (`_delete_put_back`), so none holds another's delete. A
        secret whose delete then fails is owed, and the next cleanup deletes it beside its own
        work (on threads of its own from its start, so a stalled one holds none of that
        cleanup's deletes), since its Job, gone, lists it no more: its own item's cleanup (the
        retry) waits on it at its end and fails when it fails; another item's neither waits on it
        nor fails for it, nor starts it while an earlier one's delete of it runs; owed in
        memory only, but every per-job secret names its Job as its owner (`KubeJobs.launch`),
        so the cluster's garbage collector deletes one whose Job is gone even when this kernel
        restarts first. No Secret is ever listed: the kernel's Role has no list on secrets. Then
        the Jobs are read by
        at most `_READERS` threads of this cleanup (and `_READERS_ALL` of the process's cleanups at
        once), and each Job is deleted as soon as its own read is back, or when `READ_SECONDS` from
        the start have passed, whichever comes first: a stalled or failed read never keeps a Job (a
        cancelled worker) running, nor holds the delete of another, and no reader that cannot start
        (none free, or the thread refused) holds any: its Jobs go unread. A read back later still
        counts the Job; one that fails leaves it uncounted, never undeleted. Then the cleanup fails
        as a delete the cluster refused does, and is retried."""
        names = list(dict.fromkeys(names))
        first: Exception | None = None
        back = threading.Condition()
        # This cleanup's own secrets: each deleted on a thread of its own, side by side, so a
        # stalled one holds only its own Job's delete (until the deadline), never another's.
        # Started before anything else, owed ones included, so none takes their threads.
        initial = self._start_deletes(names if secrets else [], back=back)
        mine = {item} if item else set()
        mine |= {m.group(1) for m in map(_JOB_NAME.fullmatch, names) if m is not None}
        with self._owing:
            owed = [n for n in self._owed if n not in names] if secrets else []
            # Another item's whose delete runs already is not started twice: a stalled orphan
            # takes one thread at most, however many cleanups come after it.
            others = [n for n in owed if _owner(n) not in mine and n not in self._deleting]
        # Secrets owed by this item's earlier cleanups (this is their retry) are deleted beside
        # this one's work, each on its own thread, and waited on only at its end: none holds
        # this one's deletes. Other items' are deleted beside it too, never waited on and never
        # failing it: an orphan holds no other item's cleanup (owed still when they fail).
        owing = self._start_deletes([n for n in owed if _owner(n) in mine])
        self._start_deletes(others, owe=True)
        stay = _STAY.get()
        pending = list(reversed(names))  # popped from the end: read in order
        read: dict[str, tuple[str, JobStatus | None]] = {}
        early: set[str] = set()  # deleted before their reads came back: counted by the reader
        cut = False

        def settled(name: str) -> bool:  # its secret's delete back, or never threaded
            return not secrets or name in initial.done or name in initial.inline

        def reading() -> None:
            try:
                while True:
                    with back:
                        if cut or not pending:
                            return
                        name = pending.pop()
                    got = self._read(name)
                    with back:
                        if not cut and name not in early:
                            read[name] = got
                            back.notify_all()
                            continue
                    if got[1] is not None:  # back after its delete: counted here, on its own
                        try:
                            self._telemetry.ended(name, got[1], stay)
                        except Exception:  # telemetry never fails the call it watches
                            log.exception("telemetry of the Job %s", name)
            finally:
                _READER_SLOTS.release()

        readers = 0
        for _ in range(min(_READERS, len(names))):
            if not _READER_SLOTS.acquire(blocking=False):
                break
            try:
                threading.Thread(target=reading, name="job-read", daemon=True).start()
            except Exception:  # no thread: its Jobs go unread, never undeleted
                _READER_SLOTS.release()
                log.warning("no thread to read the Jobs of a cleanup", exc_info=True)
                break
            readers += 1
        deadline = time.monotonic() + READ_SECONDS
        done: set[str] = set()
        gone: list[str] = []
        while len(done) < len(names):
            with back:
                # One whose secret found no thread waits for no read: its secret is deleted
                # (then its Job) at once, so no telemetry read holds that revocation.
                ready = [
                    n
                    for n in names
                    if n not in done
                    and settled(n)
                    and (n in read or not readers or (secrets and n in initial.inline))
                ]
                left = deadline - time.monotonic()
                waiting = readers or not all(settled(n) for n in names if n not in done)
                if not ready and waiting and left > 0:
                    back.wait(left)
                    continue
                if not ready:
                    cut = True
                    ready = [n for n in names if n not in done]
                got = {n: read[n] for n in ready if n in read}
                early.update(n for n in ready if n not in read)
                late = [n for n in ready if secrets and not settled(n)]
                with self._owing:  # under `back`: one back from here on is owed no more
                    self._owed.update(late)
            for name in ready:
                done.add(name)
                verdict, status = got.get(name, ("unread", None))
                if status is not None:
                    self._telemetry.seen_ended(name, status)
                elif name not in got:
                    log.warning("deleting the Job %s before its read came back", name)
                elif verdict == "unread":
                    log.warning("deleting the Job %s unread: its end goes uncounted", name)
                if name in late:
                    # Its secret's delete is not back in time: the Job (a cancelled worker)
                    # goes all the same; the secret is owed to the retry, and its owner gone,
                    # the cluster's garbage collector deletes it in any case.
                    log.warning("the delete of the Secret of %s is not back in time", name)
                    first = first or TimeoutError(f"the delete of the Secret of {name} is not back")
                # One whose delete failed, or had no thread, is not tried again here (no Secret
                # request holds any Job's delete): its Job goes, and its Secret, read once the
                # Jobs are gone, is deleted then; owed when that fails, and in any case deleted
                # by the cluster's garbage collector, its owner Job gone.
                try:
                    self._inner.delete_job(name)
                except Exception as error:
                    first = first or error
                # Its secret is looked for again even when the delete failed: the Job may be gone
                # (its ConfigMap, deleted after it, failed), and a secret put back must go too.
                gone.append(name)
        with back:
            cut = True
        if secrets:
            first = self._delete_put_back(gone) or first
        owed_error = self._finish_deletes(owing)
        first = first or owed_error
        if first is not None:
            raise first

    def _delete_put_back(self, gone: list[str]) -> Exception | None:
        """Delete the secret of each Job of `gone` that a launch's retry put back while the Job
        stood (no Job puts it back now); the first error, if any.

        Each is read (its metadata only) and deleted only when it is there again, so no Secret
        is deleted twice. The reads run on at most `_READERS` threads (within `_READERS_ALL`),
        so a stalled read holds no other Secret's; once `READ_SECONDS` have passed, every Secret
        not yet seen to is deleted unread, as is each when no reader can start, those deletes
        side by side (`_delete_side_by_side`), so a stalled one holds no other's. One whose delete
        fails is owed: the next cleanup (this one's retry) deletes it first, as no listing of
        Jobs finds it now its Job is gone; and the cluster's garbage collector deletes it in any
        case, its owner Job gone, so a restart loses no revocation."""
        pending = list(reversed(gone))  # popped from the end: in order
        done: dict[str, Exception | None] = {}
        back = threading.Condition()
        cut = False

        def checking() -> None:
            try:
                while True:
                    with back:
                        if cut or not pending:
                            return
                        name = pending.pop()
                    there = True
                    try:
                        there = self._inner.secret_minted(name) is not None
                    except Exception:  # unread: deleted all the same, as gone already is no error
                        log.debug("secret of %s", name, exc_info=True)
                    with back:
                        if cut:  # past the deadline: deleted unread already
                            return
                    outcome = self._delete_owing(name) if there else None
                    with back:
                        done[name] = outcome
                        back.notify_all()
            finally:
                _READER_SLOTS.release()

        checkers = 0
        for _ in range(min(_READERS, len(gone))):
            if not _READER_SLOTS.acquire(blocking=False):
                break
            try:
                threading.Thread(target=checking, name="secret-read", daemon=True).start()
            except Exception:  # no thread: its Secrets deleted unread
                _READER_SLOTS.release()
                log.warning("no thread to read the Secrets of a cleanup", exc_info=True)
                break
            checkers += 1
        deadline = time.monotonic() + READ_SECONDS
        with back:
            while checkers and len(done) < len(gone):
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                back.wait(left)
            cut = True
            outcomes = dict(done)
        first = next((e for e in outcomes.values() if e is not None), None)
        # Each read not back in time, or never begun: its Secret deleted unread, side by side,
        # whether or not another's delete failed.
        late = [name for name in gone if name not in outcomes]
        return self._delete_side_by_side(late) or first

    def _delete_owing(self, name: str) -> Exception | None:
        """Delete the secret `name`; when that fails it is owed (the next cleanup deletes it)."""
        try:
            self._inner.delete_secret(name)
            return None
        except Exception as error:
            with self._owing:
                self._owed.add(name)
            return error

    def _delete_side_by_side(self, names: list[str]) -> Exception | None:
        """Delete the secret of each of `names` side by side (`_start_deletes`), waiting at
        most `READ_SECONDS` for them all; the first error, if any."""
        return self._finish_deletes(self._start_deletes(names))

    def _start_deletes(
        self, names: list[str], *, back: threading.Condition | None = None, owe: bool = False
    ) -> _Deletes:
        """Start the delete of the secret of each of `names`, each on a thread of its own
        (within `_DELETERS_ALL` of the process's), and return at once; `_finish_deletes` waits
        for them. One with no thread to run on (none free, or the thread refused) is left to
        `_finish_deletes`, which deletes it there, so here none holds the caller. With `owe`,
        nothing waits on them: one that finds no thread stays owed (the next cleanup's to
        delete), as does one whose delete fails."""
        deletes = _Deletes(time.monotonic() + READ_SECONDS, back)

        def running(name: str) -> None:
            try:
                outcome = self._delete_owing(name)
                with deletes.back:
                    deletes.done[name] = outcome
                    if outcome is None:  # owed if it came back late: owed no more
                        with self._owing:
                            self._owed.discard(name)
                    deletes.back.notify_all()
            finally:
                with self._owing:
                    self._deleting.discard(name)
                _DELETER_SLOTS.release()

        for name in names:
            if not _DELETER_SLOTS.acquire(blocking=False):
                deletes.inline.append(name)
                continue
            with self._owing:
                self._deleting.add(name)
            try:
                threading.Thread(
                    target=running, args=(name,), name="secret-delete", daemon=True
                ).start()
            except Exception:  # no thread: deleted when finished, once the others have started
                with self._owing:
                    self._deleting.discard(name)
                _DELETER_SLOTS.release()
                log.warning("no thread to delete the Secret of %s", name, exc_info=True)
                deletes.inline.append(name)
                continue
            deletes.started.append(name)
        if owe and deletes.inline:
            with self._owing:
                self._owed.update(deletes.inline)
        return deletes

    def _finish_deletes(self, deletes: _Deletes) -> Exception | None:
        """Delete the secrets `_start_deletes` found no thread for, each one (no failure skips
        a later one), then wait for the started deletes until their deadline; the first error,
        if any. Only a cleanup's Secrets checked once its Jobs are gone come here, so these
        deletes, one after another only when no thread can run them, hold no Job's delete. A
        stalled delete holds no other's: one not back in time is owed (the next cleanup, this
        one's retry, deletes it) and fails the cleanup so it is retried, while its own delete
        goes on."""
        errors = [self._delete_owing(name) for name in deletes.inline]
        with deletes.back:
            while len(deletes.done) < len(deletes.started):
                left = deletes.deadline - time.monotonic()
                if left <= 0:
                    break
                deletes.back.wait(left)
            outcomes = dict(deletes.done)
            late = [name for name in deletes.started if name not in outcomes]
            with self._owing:  # under `back`: one back from here on is owed no more
                self._owed.update(late)
        for name in deletes.started:
            if name not in outcomes:  # not back in time: owed to the retry
                log.warning("the delete of the Secret of %s is not back in time", name)
                errors.append(TimeoutError(f"the delete of the Secret of {name} is not back"))
            else:
                errors.append(outcomes[name])
        return next((e for e in errors if e is not None), None)

    def delete(self, name: str) -> None:
        self._delete_read([name])

    def delete_job(self, name: str) -> None:
        self._delete_read([name], secrets=False)

    def delete_earlier(self, item: str, dispatch: int) -> None:
        """The Jobs deleted are exactly the Jobs listed, each read, then each deleted. A Job the
        listing itself shows ended (its stay timed out before any look saw it) is counted from
        the listing's conditions, outcome and reason, before any read or delete: no read cut at
        its deadline, nor one with no reader, nor one that fails, leaves its end uncounted. (Its
        labels are read only after the calling step returns, as for every Job seen to end.)"""
        listed = getattr(self._inner, "earlier_listed", None)
        if listed is None:  # a jobs port that lists names only: each Job counted by its read
            self._delete_read(self._inner.earlier(item, dispatch), item=item)
            return
        jobs: list[tuple[str, JobStatus | None]] = listed(item, dispatch)
        for name, status in jobs:
            if status is not None:
                try:
                    self._telemetry.seen_ended(name, status)
                except Exception:  # telemetry never fails the cleanup it watches
                    log.exception("telemetry of the Job %s", name)
        self._delete_read([name for name, _ in jobs], item=item)

    def earlier(self, item: str, dispatch: int) -> list[str]:
        return self._inner.earlier(item, dispatch)

    def secret_minted(self, name: str) -> str | None:
        return self._inner.secret_minted(name)

    def refresh_secret(self, name: str, token: str, stamp: str) -> None:
        self._inner.refresh_secret(name, token, stamp)
