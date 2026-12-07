"""What the kernel service exports (SY-DEC-036 item 13): its metrics and the spans of each stay.

Not kernel (SY-DEC-010): the kernel's own packages stay as they are, and the service wraps what
it hands the engine and the observer, so every series is a projection of what the kernel
records anyway.

Metrics (`sortyard.telemetry`, Prometheus text at `/metrics`), labelled by project and lane:

  sortyard_item_transitions_total{project,lane,from_state,state,cause}
      every recorded transition, counted once: counted when the ledger holds it (its run row),
      whether or not the record step then failed (a withdrawal's Job cleanup), and claimed in
      the database (`sortyard.transition_counted`) in the transaction that reads that row, so
      a retried or overlapping step, in this process or a restarted one, counts nothing more.
      It is counted (and its span queued) before that claim commits, so a process that stops
      first leaves it unclaimed for the next attempt, and a failed commit takes it back. Its labels,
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
      cleanup counts each Job its listing shows ended from that listing's own conditions
      (no further read), so one that ended unobserved (its stay timed out first) is counted
      too; telemetry never reads or deletes anything of a cleanup's own: its deletes (each
      per-job Secret, and a running Job's delete beside it, on bounded threads of their own,
      Secret deletes apart from Job deletes so none waits on the other's) are the jobs
      port's, and once every Secret's delete is tried (a running Job's delete, stalled or not,
      is not waited for), the ended Jobs' outcomes are written owed
      (`sortyard.job_counted`, waited for `OWE_SECONDS` at most) before those Jobs' deletes,
      so a kernel that stops before counting one leaves it to the next kernel's sweep;
      and every Job launched, or read running by a look, and not yet seen to end is read again
      every `SWEEP_SECONDS`, on a thread of its own that runs whether or not any owner call or
      look comes (none waits on it), so one the cluster removes itself
      (`ttlSecondsAfterFinished`) before any delete is counted before it goes: one whose stay
      timed out while its item then waits where nothing calls, and one a kernel launched
      before it restarted (the restarted kernel's first look at it reads it running).

An owner call's or a look's counts (its own, its dispatches, the Jobs it saw end) are labelled
on a thread of their own after it returns: the call never waits on a label's database read.
When that thread's backlog is full, a count is counted at once with the labels already known
(`unknown` for any not), never dropped: every dispatch and Job end claimed is counted.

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
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, ClassVar

from sortyard.kernel.item import Owner, Payload, Record
from sortyard.kernel.observer import Look
from sortyard.kernel.store import Conn
from sortyard.lane.jobs import RUNNING, JobStatus, PodsUnread, job_phase
from sortyard.lane.jobs import Jobs as JobsPort
from sortyard.lane.runtime import Runtime
from sortyard.lane.worker import item_label
from sortyard.telemetry import STATE_BUCKETS, Registry, Tracer, span_id, trace_id

log = logging.getLogger(__name__)

UNKNOWN = "unknown"
SERVICE = "sortyard-kernel"
_REMEMBERED = 10_000  # dispatches and job ends counted, kept to count each once
SWEEP_SECONDS = 60.0  # how often the Jobs launched and not yet seen to end are read again
OWE_SECONDS = 2.0  # how long a cleanup waits, at most, for its ended Jobs' owed rows
# How long a count deferred to an owed-row write (a claim that failed) waits for it, at most:
# a write not committing by then is abandoned (it rolls back) and the Job is counted here.
OWE_DEADLINE_SECONDS = 30.0
_OWE_WRITERS = 2  # owed-row writers alive at once, at most (a stalled one counts until it ends)
_DELETERS = 8  # threads deleting a cleanup's Jobs at once, at most (the calling one included)
# Of those, the threads deleting Secrets and those deleting Jobs (and their ConfigMaps): apart,
# so Job deletes that stall hold no Secret delete, and Secret deletes that stall no Job's.
_SECRET_DELETERS = _DELETERS // 2
_JOB_DELETERS = _DELETERS - _SECRET_DELETERS - 1
_RECLAIMERS = 4  # threads claiming again Jobs whose owed write did not commit, at most
# Reclaiming threads alive at all, at most, those a deadline released while stalled in the
# ledger included: past it, Jobs waiting wait until one of those returns from the ledger.
_RECLAIM_THREADS = 4 * _RECLAIMERS
_OWED_PER_ITEM = 1_000  # an item's transitions owed their counts, at most
_CALL_ONLY = ("_ended", "_owed", "_owing")  # what a call holds of its own, never kept past it
_BACKLOG = 10_000  # counts waiting for their labels; one past it is counted with known labels
# A Job's name: sy-<item label>-<dispatch>, or -f<n> after it for a failover's.
_JOB_NAME = re.compile(r"sy-([0-9a-f]+)-([0-9]+)(?:-f[0-9]+)?")
_LANDED = (
    "SELECT r.state, r.from_state, r.cause, r.entered_at, p.entered_at,"
    " e.doc -> 'facts' ->> 'outcome', e.doc -> 'facts' ->> 'default'"
    " FROM sortyard.item_run AS r"
    " LEFT JOIN sortyard.item_run AS p ON (p.workspace_id, p.item_id, p.sequence)"
    "   = (r.workspace_id, r.item_id, r.sequence - 1)"
    # The transition's Event (its outcome and its default, as the ledger holds them): a span
    # recounted from the ledger alone (after a restart) carries what a live one does.
    " LEFT JOIN sortyard.event AS e ON e.id = r.event_id"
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
# The ledger's transitions not yet counted, oldest first per item: the durable list of what is
# owed (a count that failed, in a kernel since restarted or whose in-process list forgot it).
_UNCOUNTED = (
    "SELECT r.workspace_id, r.item_id, r.sequence FROM sortyard.item_run AS r"
    " LEFT JOIN sortyard.transition_counted AS c"
    "   ON (c.workspace_id, c.item_id) = (r.workspace_id, r.item_id)"
    " WHERE r.sequence > coalesce(c.sequence, 0)"
    " ORDER BY r.workspace_id, r.item_id, r.sequence LIMIT %s"
)
_UNCOUNTED_READ = 1_000  # transitions recounted from the ledger per sweep, at most
# A Job seen to end, claimed for counting once across restarts; old claims pruned on the way
# (counted ones only: a row still owed is pruned by nothing, however old, until it is counted).
# A claim is kept longer than the Job it claims can be: never less than `_CLAIM_DAYS`, and past
# twice the worker Job's configured retention after it ended and a day more (`claim_seconds`),
# so no Job the cluster still holds is seen again unclaimed and counted twice.
# A Job owed (written by a cleanup before its delete) is claimed by the same statement.
_JOB_CLAIM = (
    "WITH pruned AS (DELETE FROM sortyard.job_counted"
    " WHERE counted AND counted_at < now() - make_interval(secs => %s)"
    " AND (workspace_id, job_name) <> (%s, %s))"
    " INSERT INTO sortyard.job_counted AS c (workspace_id, job_name) VALUES (%s, %s)"
    " ON CONFLICT (workspace_id, job_name) DO UPDATE SET counted = true WHERE NOT c.counted"
    " RETURNING c.job_name"
)
# A Job a cleanup lists ended, owed before its delete: what its count needs, durably. One this
# process counted already (its claim failed) is written counted: a claim, never owed again.
_JOB_OWE = (
    "INSERT INTO sortyard.job_counted"
    " (workspace_id, job_name, item_id, stay_state, phase, reason, counted)"
    " VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING"
)
_JOBS_OWED = (
    "SELECT workspace_id, job_name, item_id, stay_state, phase, reason"
    " FROM sortyard.job_counted WHERE NOT counted ORDER BY counted_at LIMIT %s"
)
_CLAIM_DAYS = 30


def claim_seconds(job_ttl: int) -> int:
    """How long a counted Job's claim is kept, for workers whose finished Jobs are kept
    `job_ttl` seconds: past any such Job's life, with room for a retention since shortened."""
    return max(_CLAIM_DAYS * 86400, 2 * max(int(job_ttl), 0) + 86400)


_STAGE = (
    "SELECT state FROM sortyard.item_run WHERE workspace_id = %s AND item_id = %s"
    " AND dispatch = %s ORDER BY sequence LIMIT 1"
)

# The stay an owner or a look is answering, for the jobs port it calls.
_STAY: contextvars.ContextVar[Payload | None] = contextvars.ContextVar("stay", default=None)
# Set while a cleanup's thread settles an owed write that never started: no ledger call is
# made inline there (a reclaim with no thread of its own waits for one instead).
_NO_INLINE: contextvars.ContextVar[bool] = contextvars.ContextVar("no_inline", default=False)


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
        # The labels of the items seen last (at most `_REMEMBERED`, least recently used out
        # first): an item not among them is read again, so the cache never outgrows that.
        self._where: OrderedDict[tuple[str, str], Where] = OrderedDict()
        self._ended: OrderedDict[str, None] = OrderedDict()
        self._launched: OrderedDict[str, None] = OrderedDict()
        self._stages: OrderedDict[str, str] = OrderedDict()
        # The Jobs launched (or read running) and not yet seen to end, with the stay that
        # launched each. Never capped as the caches are: an entry leaves only when its Job is
        # seen to end or gone, so it is bounded by the Jobs the cluster holds, and no launch
        # evicts another open Job from the sweep before it is counted.
        self._open: OrderedDict[str, Payload] = OrderedDict()
        self._counted_jobs: _CountedJobs | None = None
        self._clock, self._swept_at = clock, clock()
        self._sweeping = threading.Lock()
        self._sweeper: threading.Thread | None = None
        self._ticker: threading.Thread | None = None
        self._recovery: threading.Thread | None = None
        # Counts waiting for their labels (database reads), labelled on a thread of their own.
        self._backlog: queue.Queue[Callable[[], None]] = queue.Queue(maxsize=_BACKLOG)
        self._labeller: threading.Thread | None = None
        self._lock = threading.Lock()
        # Transitions recorded whose count failed, by item, in order: retried before the
        # item's next and by the sweep timer.
        self._ledger: Callable[[], Conn] | None = None
        self._owed: OrderedDict[tuple[str, str], list[tuple[Payload, Callable[[], Conn]]]] = (
            OrderedDict()
        )
        self._retrying = threading.RLock()
        # The owed-row writers alive (`owe_ended`): a cleanup finding none free writes no
        # owed row (its Jobs are counted in this process), so stalled writers never pile up.
        self._writers = threading.BoundedSemaphore(_OWE_WRITERS)
        # Jobs to claim again (their owed write did not commit), in order, and the threads
        # claiming them (`_RECLAIMERS` at most); `drain` waits for both to empty.
        self._reclaimed = threading.Condition()
        self._reclaims: deque[tuple[str, dict[str, str], Payload]] = deque()
        self._reclaiming = 0
        self._reclaim_threads = 0  # alive, a stalled one its deadline released included
        # Names whose claim is in flight on a reclaiming thread (its row perhaps locked), and
        # whether the shutdown write holds Jobs taken out of `_reclaims` (`_owe_waiting`).
        self._claiming: dict[str, int] = {}
        self._owing_out = False
        # The Jobs this process counted with no claim in the ledger (their claim failed): a
        # cleanup listing one ended later writes it counted, never owed, so no sweep counts it
        # again. And the Jobs a cleanup is writing owed (each its write): a claim failing while
        # that write is in flight counts its Job only if the write does not commit.
        self._unclaimed: OrderedDict[str, None] = OrderedDict()
        self._owings: OrderedDict[str, _Owing] = OrderedDict()
        # How long a counted Job's claim is kept (`claim_seconds`; `keep_jobs` sets it).
        self.claim_seconds = claim_seconds(0)

    def keep_jobs(self, job_ttl: int) -> None:
        """Worker Jobs are kept `job_ttl` seconds after they end: keep their claims past it."""
        self.claim_seconds = claim_seconds(job_ttl)

    def _claim(self, seen: OrderedDict[Any, Any], key: Any, value: Any = None) -> bool:
        """True the first time `key` is claimed (of the last `_REMEMBERED`)."""
        with self._lock:
            if key in seen:
                return False
            seen[key] = value
            while len(seen) > _REMEMBERED:
                seen.popitem(last=False)
            return True

    def _keep_open(self, name: str, stay: Payload) -> None:
        """Keep the Job `name` to be swept, as of `stay` (what the call holds of its own
        left out), unless kept already; nothing else kept is evicted for it."""
        kept = {k: v for k, v in stay.items() if k not in _CALL_ONLY}
        with self._lock:
            self._open.setdefault(name, kept)

    # Labels.

    def where(self, connect: Callable[[], Conn], tenant: str, item: str) -> Where:
        """The item's project and lane (fixed at admission, so kept once read, for the last
        `_REMEMBERED` items used)."""
        if (known := self._known(tenant, item)) is not None:
            return known
        with connect() as conn:
            return self._where_in(conn, tenant, item)

    def _where_of(self, connect: Callable[[], Conn], tenant: str, item: str, read: bool) -> Where:
        """`where`, or with `read` false only what is kept (no database read)."""
        if read:
            return self.where(connect, tenant, item)
        return self._known(tenant, item) or Where(UNKNOWN, UNKNOWN)

    def _known(self, tenant: str, item: str) -> Where | None:
        key = (tenant, item)
        with self._lock:
            if (known := self._where.get(key)) is not None:
                self._where.move_to_end(key)
            return known

    def _where_in(self, conn: Conn, tenant: str, item: str) -> Where:
        """The item's labels read on `conn` (in its transaction), and kept."""
        if (known := self._known(tenant, item)) is not None:
            return known
        key = (tenant, item)
        row = conn.execute(
            # The project only as the workspace's project record of it: a string an item
            # merely stores (a lane with no project allowlist admits any) is no label.
            "SELECT p.id, s.lane FROM sortyard.item AS i"
            " LEFT JOIN sortyard.project AS p"
            "   ON (p.workspace_id, p.id) = (i.workspace_id, i.project_id)"
            " LEFT JOIN sortyard.item_spec AS s"
            "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
            " WHERE i.workspace_id = %s AND i.id = %s",
            (tenant, item),
        ).fetchone()
        if row is None:
            return Where(UNKNOWN, UNKNOWN)
        found = Where(str(row[0] or UNKNOWN), str(row[1] or UNKNOWN))
        with self._lock:
            self._where[key] = found
            self._where.move_to_end(key)
            while len(self._where) > _REMEMBERED:
                self._where.popitem(last=False)
        return found

    # The wrappers.

    def instrument(self, runtime: Runtime, connect: Callable[[], Conn]) -> Runtime:
        owners = {name: self._owner(name, call, connect) for name, call in runtime.owners.items()}
        looks = {
            name: self._owner(f"look:{name}", look, connect) for name, look in runtime.looks.items()
        }
        record = self._record(runtime.record, connect)
        # The sweep timer runs from the start: what a kernel before this one owed is counted.
        self._ledger = connect
        self._tick_beside()
        return replace(runtime, owners=owners, looks=looks, record=record)

    def _owner(self, name: str, call: Owner | Look, connect: Callable[[], Conn]) -> Owner | Look:
        @functools.wraps(call)
        def wrapped(stay: Payload) -> Payload | None:
            held: Payload = {**stay, "_connect": connect, "_ended": [], "_owed": set()}
            token = _STAY.set(held)
            result = "error"
            try:
                reply = call(stay)
                result = "open" if reply is None else "answered"
                return reply
            finally:
                _STAY.reset(token)
                ended, answered = self._claim_ended(held), result

                def count(read: bool = True) -> None:
                    self._ended_after(held, ended, read)
                    self._count_call(name, stay, answered, connect, read)

                self._later(count)
                self._sweep_beside()

        return wrapped

    def _later(self, work: Callable[..., None]) -> None:
        """Run `work()` (a count and the database reads of its labels) on the labelling thread:
        a call or look never waits on a label read, so a stalled lookup never holds the next
        look (one that deletes an ended Job's per-job Secret). When the backlog is full, the
        count (claimed already, so never counted again) is counted at once with the labels
        already known and no database read, `work(read=False)`: a label is lost (`unknown`),
        never the count, and nothing waits."""
        with self._lock:
            if self._labeller is None or not self._labeller.is_alive():
                self._labeller = threading.Thread(
                    target=self._label, name="telemetry-labels", daemon=True
                )
                self._labeller.start()
        try:
            self._backlog.put_nowait(work)
        except queue.Full:
            log.warning("telemetry backlog full: a count was labelled from what is known")
            try:
                work(read=False)
            except Exception:  # telemetry never fails what it watches
                log.exception("telemetry labels")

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

    def drain(self, timeout: float = 30.0) -> None:
        """At shutdown: the counts waiting for labels counted, the Jobs waiting to be claimed
        again claimed, and the spans buffered sent, within about `timeout` seconds."""
        deadline = time.monotonic() + timeout
        try:
            self.settled(max(0.0, deadline - time.monotonic()))
            # Jobs being claimed again: their counts are in no queue `settled` waits for. Those
            # still waiting when the time left nears its end (every reclaiming thread stalled)
            # are written owed to the ledger, so the next kernel's sweep counts them.
            left = deadline - time.monotonic()
            if not self.reclaimed(max(0.0, left - min(OWE_SECONDS, left / 2))):
                self._owe_waiting(max(0.0, deadline - time.monotonic()))
            self.settled(max(0.0, deadline - time.monotonic()))
            self.tracer.close(max(0.0, deadline - time.monotonic()))
        except Exception:  # telemetry never fails what it watches
            log.exception("telemetry drain")

    def _count_call(
        self,
        name: str,
        stay: Payload,
        result: str,
        connect: Callable[[], Conn],
        read: bool = True,
    ) -> None:
        try:
            where = self._where_of(connect, str(stay["tenant"]), str(stay["item"]), read)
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
            held: Payload = {**transition, "_connect": connect, "_ended": [], "_owed": set()}
            token = _STAY.set(held)
            try:
                record(transition)
            finally:
                _STAY.reset(token)
                ended = self._claim_ended(held)
                # Labelled on the labelling thread: no later step waits on these reads.
                self._later(lambda read=True: self._ended_after(held, ended, read))
                self._count_owed(transition, connect)

        return wrapped

    def _count_owed(self, transition: Payload, connect: Callable[[], Conn]) -> None:
        """Count `transition` after any of its item's transitions whose count failed (a
        transient database error after the ledger write): those are retried first, in order,
        since a claim keeps only the highest sequence counted and a later one claimed first
        would leave them uncountable. One that fails again holds the later ones owed behind
        it; the sweep timer retries what is owed though no later transition comes."""
        key = (str(transition["tenant"]), str(transition["item"]))
        with self._lock:
            owed = self._owed.setdefault(key, [])
            owed.append((dict(transition), connect))
            del owed[:-_OWED_PER_ITEM]  # a database down for good keeps no item's list growing
            self._owed.move_to_end(key)
            while len(self._owed) > _REMEMBERED:
                self._owed.popitem(last=False)
        self._retry_owed(key)
        with self._lock:
            pending = bool(self._owed)
        if pending:
            self._tick_beside()

    def _retry_owed(self, key: tuple[str, str]) -> None:
        with self._retrying:
            while True:
                with self._lock:
                    owed = self._owed.get(key)
                    if not owed:
                        self._owed.pop(key, None)
                        return
                    transition, connect = owed[0]
                if not self._recorded_once(transition, connect):
                    return  # owed still: retried with the next of its item, or by the timer
                with self._lock:
                    if owed and owed[0][0] is transition:
                        owed.pop(0)

    def retry_owed(self) -> None:
        """Retry every count owed (a transition whose count failed): those this process holds,
        then those the ledger holds unclaimed, so none is lost to a restart or to the
        in-process list's bound. Jobs left waiting to be claimed again because no reclaiming
        thread could start (refused on a cleanup's thread, say) get one here, so none waits
        for a claim nothing would ever start."""
        self._start_reclaimer()
        with self._lock:
            keys = list(self._owed)
        for key in keys:
            self._retry_owed(key)
        connect = self._ledger
        if connect is not None:
            try:
                self.recount_ledger(connect)
            finally:
                self.recount_jobs(connect)

    def recount_ledger(self, connect: Callable[[], Conn]) -> None:
        """Count the ledger's transitions not yet claimed, each item's in order, stopping at
        an item's first that fails again (retried at the next sweep)."""
        with connect() as conn:
            rows = conn.execute(_UNCOUNTED, (_UNCOUNTED_READ,)).fetchall()
        failed: set[tuple[str, str]] = set()
        for tenant, item, sequence in rows:
            key = (str(tenant), str(item))
            if key in failed:
                continue
            transition = {"tenant": key[0], "item": key[1], "sequence": int(sequence)}
            with self._retrying:
                if not self._recorded_once(transition, connect):
                    failed.add(key)

    def _recorded_once(self, transition: Payload, connect: Callable[[], Conn]) -> bool:
        """Count the transition when the ledger holds it, as the ledger holds it, once: the run
        row is read, the transition claimed and counted in one transaction, before it commits.
        A row lock serializes overlapping claims, so of attempts at one sequence (retried,
        overlapping, or in a restarted kernel) exactly one finds it unclaimed. A process that
        stops before the commit leaves it unclaimed (its counts and span gone with it), so the
        next attempt counts it; a commit that fails takes back what was counted. False when it
        failed so (it is owed, and retried)."""
        tenant, item = str(transition["tenant"]), str(transition["item"])
        sequence = int(transition["sequence"])
        undo: list[Callable[[], None]] = []
        try:
            with connect() as conn:
                landed = conn.execute(_LANDED, (tenant, item, sequence)).fetchone()
                if landed is None:
                    return True  # not recorded: the step failed first, and its retry counts it
                # Its labels before its claim, in the claim's transaction: a failed label read
                # rolls the claim back (its retry counts it).
                where = self._where_in(conn, tenant, item)
                claimed = conn.execute(_CLAIM, (tenant, item, sequence)).fetchone()
                if claimed is None:
                    return True  # counted already
                state, left, cause, entered, since, outcome, default = landed
                row = {"state": state, "from_state": left, "cause": cause}
                # The attempt's own facts only when it is the one held; its outcome and its
                # default always the ledger's Event's, so a recounted span carries them too.
                ours = all(transition.get(key) == value for key, value in row.items())
                stored = {**(transition if ours else {}), "tenant": tenant, "item": item}
                stored |= {"sequence": sequence, **row, "entered_at": entered}
                stored |= {"outcome": outcome, "default": default}
                # Counted and its span queued before the claim commits: no claim outlives a
                # count it was never published as.
                self._transition(stored, since, where, undo)
        except Exception:  # telemetry never fails the step it watches
            for take_back in reversed(undo):
                take_back()
            log.exception("telemetry of %s %s (retried)", tenant, item)
            return False
        return True

    def _transition(
        self,
        transition: Payload,
        since: datetime | None,
        where: Where,
        undo: list[Callable[[], None]],
    ) -> None:
        """Count the transition, its time in state and its span, each with its take-back added
        to `undo` once done."""
        left, cause = transition.get("from_state"), str(transition["cause"])
        labels: dict[str, Any] = {
            "project": where.project,
            "lane": where.lane,
            "from_state": str(left or ""),
            "state": str(transition["state"]),
            "cause": cause,
        }
        self.transitions.inc(**labels)
        undo.append(lambda: self.transitions.inc(-1.0, **labels))
        if left is None or since is None:
            return
        entered = transition["entered_at"]
        if not isinstance(entered, datetime):
            entered = datetime.fromisoformat(str(entered))
        seconds = max(0.0, (entered - since).total_seconds())
        stayed = {"project": where.project, "lane": where.lane, "state": left}
        self.time_in_state.observe(seconds, **stayed)
        undo.append(lambda: self.time_in_state.unobserve(seconds, **stayed))
        tenant, item, sequence = transition["tenant"], transition["item"], transition["sequence"]
        trace = trace_id(str(tenant), str(item))
        span = span_id(str(tenant), str(item), str(int(sequence) - 1))
        evicted = self.tracer.span(
            f"stay {left}",
            trace=trace,
            span=span,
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
        # Its withdrawal puts back the span it evicted from a full outbox (a committed one).
        undo.append(lambda: self.tracer.withdraw(trace, span, evicted))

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

    def _tick_beside(self) -> None:
        """Start, once each, the threads that run every SWEEP_SECONDS on their own: the Job
        sweep (a Job whose stay timed out is read again though no owner call or look ever
        comes after it) and the ledger's recovery (the counts owed). Each on a thread of its
        own: a stalled telemetry database read never holds the reads of the cluster's Jobs,
        which one the cluster removes (`ttlSecondsAfterFinished`) is not waited for."""
        with self._lock:
            if self._ticker is None or not self._ticker.is_alive():
                self._ticker = threading.Thread(
                    target=self._tick, args=(self.sweep,), name="job-sweep-timer", daemon=True
                )
                self._ticker.start()
            if self._recovery is None or not self._recovery.is_alive():
                self._recovery = threading.Thread(
                    target=self._tick, args=(self.retry_owed,), name="ledger-retry", daemon=True
                )
                self._recovery.start()

    def _tick(self, work: Callable[[], None]) -> None:
        while True:
            time.sleep(SWEEP_SECONDS)
            try:
                work()
            except Exception:  # telemetry never fails what it watches
                log.exception("telemetry %s", getattr(work, "__name__", "timer"))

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

    def _job_labels(self, name: str, stay: Payload | None, read: bool = True) -> tuple[Where, str]:
        """The project, lane and stage of the Job `name`: of the item whose stay or record step
        is running (`stay`), and the state of the stay that dispatched it; with `read` false,
        only what is kept (no database read)."""
        if stay is None:
            return Where(UNKNOWN, UNKNOWN), UNKNOWN
        connect, tenant, item = stay["_connect"], str(stay["tenant"]), str(stay["item"])
        try:
            where = self._where_of(connect, tenant, item, read)
        except Exception:
            where = Where(UNKNOWN, UNKNOWN)
        with self._lock:
            stage = self._stages.get(name)
        if stage is not None:
            return where, stage
        named = _JOB_NAME.fullmatch(name)
        if named is not None and named.group(1) == item_label(tenant, item):
            # A dispatch of this item: its stage is the state that dispatch was made in, which
            # the stay running now (a cleanup's, a later stay's) need not be. Unread (no read,
            # or the read failed), it is `unknown`, never the running stay's state.
            if not read:
                return where, UNKNOWN
            try:
                with connect() as conn:
                    row = conn.execute(_STAGE, (tenant, item, int(named.group(2)))).fetchone()
            except Exception:
                log.debug("no stage for %s", name, exc_info=True)
                return where, UNKNOWN
            if row is not None:
                return where, str(row[0])
        return where, str(stay.get("state") or UNKNOWN)

    def launched(self, name: str) -> None:
        if not self._claim(self._launched, name):
            return
        stay = _STAY.get()
        if stay is None:
            return
        stage = str(stay.get("state"))
        self._claim(self._stages, name, stage)
        self._keep_open(name, stay)
        self._tick_beside()

        def count(read: bool = True) -> None:
            where, _ = self._job_labels(name, stay, read)
            self.dispatches.inc(project=where.project, lane=where.lane, stage=stage)

        self._later(count)  # its labels never hold the call that launched it

    def seen_running(self, name: str) -> None:
        """The Job `name` was read running by the call that is running: kept to be swept, as
        of that call's stay, unless it is kept or seen to end already. So a Job launched before
        the kernel restarted is swept too once a look has read it."""
        stay = _STAY.get()
        if stay is None:
            return
        with self._lock:
            if name in self._ended or name in self._open:
                return
        self._keep_open(name, stay)
        self._tick_beside()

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

    def _ended_after(
        self, held: Payload, ended: list[tuple[str, JobStatus]], read: bool = True
    ) -> None:
        for name, status in ended:
            try:
                self._count_ended(name, status, held, read)
            except Exception:  # telemetry never fails the call it watches
                log.exception("telemetry of the Job %s", name)

    def owe_ended(self, ended: list[tuple[str, JobStatus]]) -> None:
        """`owe_begin`, then what it returns: the owed write, waited for, then the counts."""
        self.owe_begin(ended)()

    def owe_begin(self, ended: list[tuple[str, JobStatus]]) -> Callable[[], bool]:
        """Start the owed write of the Jobs `ended` on a thread of its own, and return what
        waits for it (`OWE_SECONDS` at most) and then counts them. What the caller does between
        the two holds no ledger write: the write runs meanwhile. What it returns is false only
        when no thread could be had for the write, even when tried again: no owed row was even
        attempted, so the caller must not delete those Jobs (their outcomes would then live
        only in this process); a later cleanup lists them again and writes them owed.

        The Jobs `ended`, listed ended by a cleanup, are deleted next: their outcomes are
        written owed to the ledger first (one transaction, no label read), so a kernel that
        stops before counting them leaves them owed to the next sweep, never lost with the
        Jobs; then each is counted as every Job seen to end is (its claim takes the owed row).

        The write runs on a thread of its own and is waited for `OWE_SECONDS` at most: a slow
        or unreachable database never holds a cleanup's deletes longer (and only ended Jobs'
        deletes wait at all: a running Job is deleted before it). A write not done in time,
        or failed, holds nothing: each count is still made in this process. At most
        `_OWE_WRITERS` writers are alive at once: while that many are stalled (a database that
        neither answers nor refuses), a cleanup starts none and waits for none, so no thread
        is left behind per cleanup."""
        stay = _STAY.get()
        if ended and stay is not None and "_connect" in stay and self._writers.acquire(False):
            connect, written = stay["_connect"], threading.Event()
            owing = _Owing()
            with self._lock:
                # Decided with the claims' fallback (`_unclaimed_count`) under one lock: a Job
                # counted unclaimed is written counted; any other is owed by this write.
                counted = {name for name, _ in ended if name in self._unclaimed}
                for name, _ in ended:
                    if name not in counted:
                        self._owings[name] = owing
                        self._owings.move_to_end(name)
                while len(self._owings) > _REMEMBERED:
                    self._owings.popitem(last=False)
            rows = [
                (
                    str(stay["tenant"]),
                    name,
                    str(stay["item"]),
                    str(stay.get("state") or UNKNOWN),
                    status.phase,
                    status.reason or UNKNOWN,
                    name in counted,
                )
                for name, status in ended
            ]

            def write() -> None:
                done = False
                try:
                    with connect() as conn:
                        conn.execute(f"SET LOCAL statement_timeout = {int(OWE_SECONDS * 1000)}")
                        for row in rows:
                            conn.execute(_JOB_OWE, row)
                        if not owing.committing():
                            raise _Abandoned  # counted here meanwhile: rolled back
                    done = True
                    written.set()
                except Exception:
                    log.debug("no owed rows for the Jobs of %s", stay["item"], exc_info=True)
                finally:
                    self._writers.release()
                    owing.settle(done)

            def start() -> bool:
                try:
                    threading.Thread(target=write, name="job-owe", daemon=True).start()
                except Exception:  # no thread to be had (a resource limit, memory): not started
                    log.warning("no thread for the owed rows of %s", stay["item"], exc_info=True)
                    return False
                return True

            started = start()
            began = time.monotonic()

            def finish() -> bool:
                nonlocal began
                if not started:
                    # The delete threads took the last slots: tried again once the Secret
                    # deletes are, still on a thread of its own, so the write is held to the
                    # same bounded wait (never run on the cleanup's thread, where a database
                    # that does not answer would hold the deletes past it). Refused again, no
                    # write is made: the permit is given back and each Job is counted here.
                    # Refused again, the Jobs stay undeleted (the caller is told): the
                    # settling's follow-ups (a poll's deferred claim) never run on this thread:
                    # with no thread to be had they wait for a reclaiming thread instead.
                    began = time.monotonic()
                    if not start():
                        self._writers.release()
                        token = _NO_INLINE.set(True)
                        try:
                            owing.settle(False)
                        finally:
                            _NO_INLINE.reset(token)
                        count()
                        return False
                owed = stay.get("_owed")
                left = max(0.0, OWE_SECONDS - (time.monotonic() - began))
                if written.wait(left) and isinstance(owed, set):
                    owed.update(name for name, _ in ended if name not in counted)
                else:
                    # Not written in time (or no set to hold it): it may still commit. Each
                    # count of these Jobs the ledger decides is settled once the write ends,
                    # owed or not.
                    pending = stay.get("_owing")
                    if not isinstance(pending, dict) and isinstance(stay, dict):
                        pending = stay["_owing"] = {}
                    if isinstance(pending, dict):
                        pending.update((name, owing) for name, _ in ended)
                count()
                return True

        else:

            def finish() -> bool:
                count()
                return True

        def count() -> None:
            for name, status in ended:
                self.seen_ended(name, status)

        return finish

    def recount_jobs(self, connect: Callable[[], Conn]) -> None:
        """Count the Jobs the ledger holds owed (a cleanup listed them ended and deleted them,
        and the kernel that did stopped before counting them), each claimed once."""
        with connect() as conn:
            rows = conn.execute(_JOBS_OWED, (_UNCOUNTED_READ,)).fetchall()
        for tenant, name, item, state, phase, reason in rows:
            # Its row is owed: a claim that fails leaves it to the next sweep, uncounted here.
            stay: Payload = {"_connect": connect, "tenant": tenant, "item": item, "state": state}
            stay = {**stay, "_owed": {str(name)}}
            try:
                self._count_ended(str(name), JobStatus(str(phase), reason=reason), stay)
            except Exception:
                log.debug("owed Job %s", name, exc_info=True)

    def _ended_claim(self, name: str) -> bool:
        with self._lock:
            self._open.pop(name, None)
        return self._claim(self._ended, name)

    def ended(self, name: str, status: JobStatus, stay: Payload | None = None) -> None:
        """Claim the Job `name` as ended now and count it on the labelling thread: its labels
        (database reads) never run on the thread that saw it end, so none holds what that
        thread does next (a Secret's delete, say)."""
        if self._ended_claim(name):
            held = stay if stay is not None else _STAY.get()
            self._later(lambda read=True: self._count_ended(name, status, held, read))

    def _count_ended(
        self, name: str, status: JobStatus, stay: Payload | None, read: bool = True
    ) -> None:
        where, stage = self._job_labels(name, stay, read)
        labels = {
            "project": where.project,
            "lane": where.lane,
            "stage": stage,
            "outcome": status.phase.lower(),
            "reason": status.reason or UNKNOWN,
        }
        owing = stay.get("_owing", {}).get(name) if stay is not None else None
        if not read or stay is None:
            if stay is not None and name in stay.get("_owed", ()):
                return  # owed in the ledger: the sweep counts it, with its labels, once
            self._unclaimed_count(name, labels, owing)
            return
        # Claimed in the database so a restarted kernel seeing the Job again counts it no more,
        # and counted before the claim commits: a process that stops first leaves it unclaimed
        # (its count gone with it), so no claim outlives a count never published. A claim that
        # fails (the database unreachable) of a Job the ledger holds no owed row for still
        # counts it: a count is not lost. One whose row is owed (written by a cleanup, or read
        # back by the sweep) is not counted, and its count is taken back when the claim's
        # commit fails: the row stays owed, so the next sweep counts it, once.
        owed = name in stay.get("_owed", ())
        counted = False
        try:
            with stay["_connect"]() as conn:
                tenant = str(stay["tenant"])
                row = conn.execute(
                    _JOB_CLAIM, (self.claim_seconds, tenant, name, tenant, name)
                ).fetchone()
                if row is None:
                    return  # counted already, by this kernel or one before it restarted
                self.job_outcomes.inc(1.0, **labels)
                counted = True
        except Exception:
            log.debug("no claim of the Job %s", name, exc_info=True)
            if owed:
                self._settle_unclaimed(labels, owed, counted)
            elif counted:
                # Counted, its claim's commit failed: as unclaimed, counted no more here.
                self.job_outcomes.inc(-1.0, **labels)
                self._unclaimed_count(name, labels, owing, stay)
            else:
                self._unclaimed_count(name, labels, owing, stay)

    def _unclaimed_count(
        self, name: str, labels: dict[str, str], owing: Any, stay: Payload | None = None
    ) -> None:
        """Count the Job `name`, which has no claim in the ledger and no owed row known to
        this call. If a cleanup's owed row for it is being written (`owing`, or one this
        process started), it is counted only if that write does not commit (owed, the sweep
        counts it); one that does not (failed, or abandoned by its deadline) leaves the count
        to the ledger first, claimed again on a thread of its own (`_owing_ended`): a kernel that
        claimed the Job meanwhile counted it, so it is not counted here as well. Otherwise it is
        counted here and remembered: a cleanup listing it ended later writes it counted, never
        owed, so no sweep counts it again."""
        with self._lock:
            if not isinstance(owing, _Owing):
                owing = self._owings.get(name)
            if not isinstance(owing, _Owing):
                self._remember_unclaimed(name)
        if isinstance(owing, _Owing):
            owing.then(lambda w: self._owing_ended(name, labels, w, stay))
            owing.bound()  # a write that stalls is abandoned by its deadline: counted here
        else:
            self.job_outcomes.inc(1.0, **labels)

    def _owing_ended(
        self, name: str, labels: dict[str, str], written: bool, stay: Payload | None
    ) -> None:
        """The owed write a count was deferred to has ended: written, the sweep counts the Job;
        not written, the ledger is asked again (`_reclaim`) on a reclaiming thread, never on
        the labelling thread, whose backlog a stalled label read can hold, nor on the write's
        or deadline's. At most `_RECLAIMERS` such threads are alive; a Job finding them all
        busy waits its turn in `_reclaims` (its count still decided by the ledger, never made
        here unclaimed for want of a thread), and `drain` waits for every one of them. A
        thread whose claim stalls past its deadline gives its place to another
        (`_start_reclaimer`), so a stalled ledger call never holds the Jobs waiting behind it."""
        if written:
            return
        if stay is None or "_connect" not in stay:
            self._settle_unclaimed(labels, False, False, name)
            return
        with self._reclaimed:
            full = len(self._reclaims) >= _BACKLOG  # past any cleanup's: counted here, unclaimed
            if not full:
                self._reclaims.append((name, labels, stay))
        if full:
            self._settle_unclaimed(labels, False, False, name)
            return
        self._start_reclaimer()

    def _start_reclaimer(self) -> None:
        """Start a reclaiming thread if Jobs wait and fewer than `_RECLAIMERS` claim them. A
        thread stalled in the ledger past its claim's deadline no longer holds its place (a
        new one takes the Jobs waiting); with `_RECLAIM_THREADS` alive, none of them free, the
        Jobs waiting stay waiting, never counted unclaimed (another kernel may have claimed
        them): the first stalled thread whose call returns starts another
        (`_reclaiming_loop`), so they are claimed once the ledger answers."""
        with self._reclaimed:
            start = (
                bool(self._reclaims)
                and self._reclaiming < _RECLAIMERS
                and self._reclaim_threads < _RECLAIM_THREADS
            )
            if start:
                self._reclaiming += 1
                self._reclaim_threads += 1
        if not start:
            return  # a reclaiming thread alive (or one returning from the ledger) takes them
        try:
            threading.Thread(target=self._reclaiming_loop, name="job-reclaim", daemon=True).start()
        except Exception:
            log.exception("telemetry of an owed Job")
            if _NO_INLINE.get():
                # On a cleanup's thread: no ledger call here. The Jobs stay waiting for the
                # next reclaiming thread to start (or for `drain`, which writes them owed).
                with self._reclaimed:
                    self._reclaiming -= 1
                    self._reclaim_threads -= 1
                    self._reclaimed.notify_all()
                return
            self._reclaiming_loop()  # no thread: claimed here, each bounded by its deadline

    def _reclaiming_loop(self) -> None:
        """Claim again, one after another, the Jobs waiting in `_reclaims`, while this thread
        holds its place (`held`): one whose claim's deadline passed gives it up and ends when
        that claim returns."""
        held = [True]
        try:
            while True:
                with self._reclaimed:
                    if not held[0]:
                        return  # released by a deadline: another thread takes the Jobs waiting
                    if not self._reclaims:
                        held[0] = False
                        self._reclaiming -= 1
                        self._reclaimed.notify_all()
                        return
                    name, labels, stay = self._reclaims.popleft()
                    self._claiming[name] = self._claiming.get(name, 0) + 1
                try:
                    self._reclaim_bounded(name, labels, stay, held)
                except Exception:  # telemetry never fails what it watches
                    log.exception("telemetry of an owed Job")
                finally:
                    with self._reclaimed:
                        if self._claiming[name] <= 1:
                            del self._claiming[name]
                        else:
                            self._claiming[name] -= 1
                        self._reclaimed.notify_all()
        finally:
            with self._reclaimed:
                self._reclaim_threads -= 1
            self._start_reclaimer()  # a place freed: Jobs left waiting for one are claimed

    def _release_reclaimer(self, held: list[bool], returned: list[bool]) -> None:
        """Give up this thread's place for the claim whose deadline passed (`returned`, that
        claim's own flag): one that has returned meanwhile (the thread perhaps on its next
        Job) keeps it, so a late deadline never releases a thread mid-claim of another Job."""
        with self._reclaimed:
            if not held[0] or returned[0]:
                return
            held[0] = False
            self._reclaiming -= 1
            self._reclaimed.notify_all()
        self._start_reclaimer()

    def _reclaim_bounded(
        self, name: str, labels: dict[str, str], stay: Payload, held: list[bool] | None = None
    ) -> None:
        returned = [False]  # this claim's own: set, under the lock, when it returns

        def follow(done: bool) -> None:
            if not done:
                self._settle_unclaimed(labels, False, False, name)
            if held is not None:
                # Abandoned by its deadline, its claim still stalled: this thread's place is
                # given up, so the Jobs waiting behind it are claimed by another.
                self._release_reclaimer(held, returned)

        gate = _Owing()  # the claim, too, is bounded by a deadline: abandoned, counted here
        gate.then(follow)
        gate.bound()
        try:
            written = self._reclaim(name, labels, stay, gate)
        except Exception:
            log.exception("telemetry of an owed Job")
            written = False
        with self._reclaimed:
            returned[0] = True
        gate.settle(written)

    def reclaimed(self, timeout: float | None = None) -> bool:
        """Wait for every Job waiting to be claimed again to be claimed (or counted here);
        True when none waits."""
        with self._reclaimed:
            return self._reclaimed.wait_for(
                lambda: not self._reclaims and self._reclaiming == 0 and not self._owing_out,
                timeout,
            )

    def _owe_waiting(self, timeout: float) -> bool:
        """At shutdown: write the Jobs still waiting to be claimed again (every reclaiming
        thread stalled) owed to the ledger, one transaction per database, waited for `timeout`
        seconds at most, so a process that stops leaves them to the next kernel's sweep, never
        lost with its memory. A Job claimed already (by another kernel meanwhile) keeps its
        claim (`ON CONFLICT DO NOTHING`), so it is not counted again; one a returning thread
        claims later takes its owed row. The Jobs written are taken out of `_reclaims` first,
        so no reclaiming thread claims one while its owed row is written: a claim that failed
        then (counted here) never leaves an owed row the sweep counts again, nor holds the row
        the write waits on. A Job whose claim is in flight (its row perhaps locked by a stalled
        thread) is not written; it stays waiting. True when every one is written; those that
        are not go back, once the write has ended (never while it may yet commit), to wait for
        a reclaiming thread (one is started if a place is free: one returning during the write
        found none waiting and ended), and are logged."""
        with self._reclaimed:
            waiting = [entry for entry in self._reclaims if entry[0] not in self._claiming]
            taken = {id(entry) for entry in waiting}
            kept = [entry for entry in self._reclaims if id(entry) not in taken]
            self._reclaims.clear()
            self._reclaims.extend(kept)
            self._owing_out = bool(waiting)
        if not waiting:
            return True
        groups: dict[int, tuple[Callable[[], Conn], list[tuple[Any, ...]]]] = {}
        for name, labels, stay in waiting:
            row = (
                str(stay["tenant"]),
                name,
                str(stay["item"]),
                str(stay.get("state") or UNKNOWN),
                labels.get("outcome") or UNKNOWN,
                labels.get("reason") or UNKNOWN,
                False,
            )
            groups.setdefault(id(stay["_connect"]), (stay["_connect"], []))[1].append(row)
        written: set[str] = set()
        pending = {entry[0] for entry in waiting}  # neither written nor put back yet
        committing: set[str] = set()  # in an open transaction: an owed row may yet land
        abandoned = [False]
        done = threading.Event()
        left: list[tuple[str, dict[str, str], Payload]] = []

        def restore() -> None:
            # The Jobs not written, put back to wait for a reclaiming thread: never one whose
            # owed row may still land (its group committing), so a Job is never claimed, and
            # counted here on a failed claim, beside an owed row the sweep counts again.
            with self._reclaimed:
                back = [e for e in waiting if e[0] in pending and e[0] not in committing]
                pending.difference_update(entry[0] for entry in back)
                left.extend(back)
                self._reclaims.extendleft(reversed(back))
                self._owing_out = False
                self._reclaimed.notify_all()
            self._start_reclaimer()  # Jobs left waiting are claimed once a place is free

        def write() -> None:
            try:
                for connect, rows in groups.values():
                    names = {str(row[1]) for row in rows}
                    with self._reclaimed:
                        if abandoned[0]:
                            break  # given up on (and its Jobs put back) by the drain
                    try:
                        with connect() as conn:
                            conn.execute(f"SET LOCAL statement_timeout = {int(OWE_SECONDS * 1000)}")
                            for row in rows:
                                with self._reclaimed:
                                    if abandoned[0]:
                                        # The Jobs not yet inserted are back in the queue;
                                        # those inserted go back once this rolls back.
                                        raise _Abandoned(",".join(sorted(names)))
                                    # From its insert until the transaction ends (committed
                                    # or rolled back), this Job's owed row may be in it: it
                                    # stays out of the queue, put back only once rolled back.
                                    # A Job whose insert is not begun is not withheld so: a
                                    # stall abandoned by the drain puts it back at once.
                                    committing.add(str(row[1]))
                                conn.execute(_JOB_OWE, row)
                            with self._reclaimed:
                                if abandoned[0]:
                                    # Given up on by the drain: roll back, no owed row; its
                                    # Jobs go back once the rollback has ended (`finally`).
                                    raise _Abandoned(",".join(sorted(names)))
                        with self._reclaimed:
                            written.update(names)
                            pending.difference_update(names)
                    except Exception:
                        log.debug("no owed rows for Jobs to claim again", exc_info=True)
                    finally:
                        with self._reclaimed:
                            committing.difference_update(names)
                            late = abandoned[0]
                        if late:
                            restore()  # a commit the drain stopped waiting for failed
            finally:
                restore()
                done.set()

        try:
            threading.Thread(target=write, name="job-owe-drain", daemon=True).start()
        except Exception:
            log.exception("telemetry of an owed Job")
            restore()
            done.set()
        if not done.wait(timeout):
            # The write stalled (its connection, say): it is abandoned, rolling back if it
            # resumes, and the Jobs whose insert it has not begun go back at once. A Job whose
            # insert has begun in a transaction still open (its owed row perhaps inserted, not
            # yet rolled back) stays with it, put back only once that transaction has ended
            # uncommitted, so no reclaiming thread claims a Job beside an owed row that may
            # still land.
            with self._reclaimed:
                abandoned[0] = True
            restore()
            with self._reclaimed:
                unwritten = sum(1 for entry in waiting if entry[0] not in written)
            log.warning("telemetry: %d Job outcomes not written owed at shutdown", unwritten)
            return False
        if left:
            log.warning("telemetry: %d Job outcomes not written owed at shutdown", len(left))
        return not left

    def _reclaim(self, name: str, labels: dict[str, str], stay: Payload, gate: _Owing) -> bool:
        """Claim the Job `name` again, its deferred owed write not committed: claimed already
        (by another kernel meanwhile), it is not counted; claimed now, it is counted. True when
        settled so; False (the claim failing, or abandoned by `gate`'s deadline before its
        commit, then rolled back) leaves it to be counted here, unclaimed, once."""
        counted = False
        try:
            with stay["_connect"]() as conn:
                conn.execute(f"SET LOCAL statement_timeout = {int(OWE_SECONDS * 1000)}")
                tenant = str(stay["tenant"])
                row = conn.execute(
                    _JOB_CLAIM, (self.claim_seconds, tenant, name, tenant, name)
                ).fetchone()
                if row is None:
                    return True  # counted already, by the kernel that claimed it
                if not gate.committing():
                    raise _Abandoned(name)  # past its deadline: counted there; roll back
                self.job_outcomes.inc(1.0, **labels)
                counted = True
            return True
        except Exception:
            log.debug("no claim of the Job %s", name, exc_info=True)
            if counted:
                self.job_outcomes.inc(-1.0, **labels)  # its commit failed: as unclaimed
            return False

    def _remember_unclaimed(self, name: str) -> None:
        self._unclaimed[name] = None
        self._unclaimed.move_to_end(name)
        while len(self._unclaimed) > _REMEMBERED:
            self._unclaimed.popitem(last=False)

    def _settle_unclaimed(
        self, labels: dict[str, str], owed: bool, counted: bool, name: str | None = None
    ) -> None:
        """A Job whose claim failed: one the ledger holds owed is left to the sweep (its count,
        if made, taken back); one it holds no owed row for is counted here, once (and, by
        `name`, remembered as counted unclaimed)."""
        if owed and counted:
            self.job_outcomes.inc(-1.0, **labels)
        elif not owed and not counted:
            if name is not None:
                with self._lock:
                    self._remember_unclaimed(name)
            self.job_outcomes.inc(1.0, **labels)


class _Abandoned(Exception):
    """An owed-row write past its deadline: rolled back, never committed."""


class _Owing:
    """The write of a cleanup's owed rows, not done when the cleanup stopped waiting for it:
    what is to follow from whether it committed runs once it ends (at once if it has).

    A count deferred to it waits `OWE_DEADLINE_SECONDS` from the write's start at most: a
    write that has not reached its commit by then (a connection that stalls, say) is abandoned,
    settles as not written, and rolls back when it resumes, so the deferred count is made here
    and the ledger holds no owed row to count it again."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._written: bool | None = None
        self._committing = False
        self._bounded = False
        self._timer: threading.Timer | None = None
        self._deadline = time.monotonic() + OWE_DEADLINE_SECONDS
        self._then: list[Callable[[bool], None]] = []

    def committing(self) -> bool:
        """Whether the write may commit: not once abandoned; once true, never abandoned."""
        with self._lock:
            if self._written is not None:
                return False
            self._committing = True
            return True

    def bound(self) -> None:
        """Abandon the write by its deadline unless it has reached its commit by then."""
        with self._lock:
            if self._bounded or self._written is not None:
                return
            self._bounded = True
            # Set under the lock its settling reads: a write that settles first cancels it.
            timer = self._timer = threading.Timer(
                max(0.0, self._deadline - time.monotonic()), self._abandon
            )
        timer.name, timer.daemon = "job-owe-deadline", True
        timer.start()

    def _abandon(self) -> None:
        with self._lock:
            self._timer = None
            if self._committing or self._written is not None:
                return
            self._written, then, self._then = False, self._then, []
        self._follow(then, False)

    def settle(self, written: bool) -> None:
        with self._lock:
            if self._written is not None:
                return  # abandoned: settled already, as not written
            self._written, then, self._then = written, self._then, []
            timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()  # settled: its deadline's thread ends now, not at the deadline
        self._follow(then, written)

    @staticmethod
    def _follow(then: list[Callable[[bool], None]], written: bool) -> None:
        for follow in then:
            try:
                follow(written)
            except Exception:  # telemetry never fails what it watches
                log.exception("telemetry of an owed Job")

    def then(self, follow: Callable[[bool], None]) -> None:
        with self._lock:
            if self._written is None:
                self._then.append(follow)
                return
            written = self._written
        follow(written)


class _Deletes:
    """A cleanup's deletes, on two lanes of bounded threads: Secret deletes on up to
    `_SECRET_DELETERS`, Job deletes (each with its ConfigMap's) on up to `_JOB_DELETERS`. No
    lane's call ever waits on the other's threads, so Job or ConfigMap deletes that stall,
    however many, hold no Secret delete, and Secret deletes that stall hold no other Job's
    cancellation. A cleanup starts a bounded number of threads, never one per Job. A thread
    that cannot start (a resource limit) is no error: a lane with no thread of its own has its
    calls run on the calling thread, in `wait`. A lane's threads stay, idle, until `close`.
    A call submitted `late` (a Secret's delete again, after its Job's) goes after every call
    not late, its own lane's or, run on the calling thread, another's: so on the calling
    thread a stalled late call holds no later Job's cancellation. The calls catch their own
    errors."""

    SECRET, JOB = "secret", "job"
    _MOST: ClassVar[dict[str, int]] = {SECRET: _SECRET_DELETERS, JOB: _JOB_DELETERS}

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._queued: dict[str, deque[Callable[[], object]]] = {
            self.SECRET: deque(),
            self.JOB: deque(),
        }
        self._late: dict[str, deque[Callable[[], object]]] = {
            self.SECRET: deque(),
            self.JOB: deque(),
        }
        self._live = {self.SECRET: 0, self.JOB: 0}
        self._running = {self.SECRET: 0, self.JOB: 0}
        self._closed = False
        self._threads: list[threading.Thread] = []

    def submit(self, lane: str, call: Callable[[], object], *, late: bool = False) -> None:
        with self._cond:
            (self._late if late else self._queued)[lane].append(call)
            start = self._live[lane] < self._MOST[lane]
            if start:
                self._live[lane] += 1
            self._cond.notify_all()
        if not start:
            return
        thread = threading.Thread(
            target=contextvars.copy_context().run,
            args=(self._work, lane),
            name="job-delete",
            daemon=True,
        )
        try:
            thread.start()
            self._threads.append(thread)
        except RuntimeError:  # no thread to be had: the calling thread runs this lane's calls
            log.warning("cleanup runs its %s deletes on fewer threads", lane)
            with self._cond:
                self._live[lane] -= 1
                self._cond.notify_all()

    def _run(self, lane: str, call: Callable[[], object]) -> None:
        try:
            call()
        except Exception:
            log.exception("cleanup delete")
        finally:
            with self._cond:
                self._running[lane] -= 1
                self._cond.notify_all()

    def _work(self, lane: str) -> None:
        while True:
            with self._cond:
                while not self._pending(lane) and not self._closed:
                    self._cond.wait()
                if not self._pending(lane):
                    self._live[lane] -= 1
                    self._cond.notify_all()
                    return
                call = (self._queued[lane] or self._late[lane]).popleft()
                self._running[lane] += 1
            self._run(lane, call)

    def _pending(self, lane: str) -> bool:
        return bool(self._queued[lane] or self._late[lane])

    def wait(self, *lanes: str, serve: tuple[str, ...] = ()) -> None:
        """Return once every call submitted to `lanes` (every lane, when none is named; those
        the calls submit included) has returned, running on this thread the calls of such a
        lane no thread of its own serves. A lane not named is not waited for: its calls, stalled
        or not, hold nothing that waits for the others. A lane in `serve` is not waited for
        either, but its calls no thread of its own serves run here too, before this returns:
        so they are never left queued behind what the caller does next. Those of a waited lane
        run first: a Secret delete run here never waits behind a Job delete run here. Calls
        submitted `late` run here only once no call not late is left to run here: a Secret's
        delete again, stalled, holds no later Job's delete."""
        lanes = lanes or (self.SECRET, self.JOB)
        served = tuple(lanes) + tuple(lane for lane in serve if lane not in lanes)
        while True:
            with self._cond:
                while True:
                    found = next(
                        (
                            (lane, queue)
                            for queues in (self._queued, self._late)
                            for lane in served
                            if (queue := queues[lane]) and not self._live[lane]
                        ),
                        None,
                    )
                    if found is not None:
                        lane, queue = found
                        call = queue.popleft()
                        self._running[lane] += 1
                        break
                    if not any(self._running[lane] or self._pending(lane) for lane in lanes):
                        return
                    self._cond.wait()
            self._run(lane, call)

    def close(self) -> None:
        """End the threads and wait for them to end. Called once `wait` has returned (or
        raised: then the calls still running end on their own), when no more calls come."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            threads, self._threads = self._threads, []
        for thread in threads:
            thread.join(1.0)  # idle, they end at once; one still in a call is left to it


class _CountedJobs:
    """The jobs port, counting each Job created and each Job seen to end."""

    def __init__(self, inner: JobsPort, telemetry: KernelTelemetry) -> None:
        self._inner, self._telemetry = inner, telemetry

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
        # per-job Secret right after this read, and no label read comes first. A read that
        # found the Job ended and then failed on its pods still counts how it ended.
        try:
            status = self._inner.status(name)
        except PodsUnread as error:
            try:
                self._telemetry.seen_ended(name, error.ended)
            except Exception:  # telemetry never fails the call it watches
                log.exception("telemetry of the Job %s", name)
            raise
        if status is not None:
            try:
                if status.phase == RUNNING:
                    self._telemetry.seen_running(name)
                else:
                    self._telemetry.seen_ended(name, status)
            except Exception:  # telemetry never fails the call it watches
                log.exception("telemetry of the Job %s", name)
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
        except PodsUnread as error:  # ended by its conditions: kept, though it may be gone now
            log.debug("pods of %s", name, exc_info=True)
            return "ended", error.ended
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

    def delete(self, name: str) -> None:
        self._inner.delete(name)

    def delete_job(self, name: str) -> None:
        self._inner.delete_job(name)

    def delete_earlier(self, item: str, dispatch: int) -> None:
        """The jobs port's own cleanup: one listing, then each listed Job deleted, its per-job
        Secret first, as the port does it. Telemetry adds no read to it: a Job the listing
        shows ended (its stay timed out before any look saw it) is counted from the listing's
        own conditions, outcome and reason.

        The deletes run on two lanes of bounded threads (`_Deletes`): Secret deletes on one, Job
        deletes (each with its ConfigMap's) on the other. A running Job's delete is submitted with
        its Secret's, never waiting for it: so Secret deletes that stall, however many, hold no
        Job's cancellation, and Job or ConfigMap deletes that stall, however many, hold no Secret's
        revocation. (A running Job deleted while its Secret's delete fails leaves no Secret for
        good: the Secret is deleted again after the Job, and it is owned by the Job, so the
        cluster's garbage collector removes it besides.) A cleanup never starts a thread per Job,
        and one that cannot start a thread runs its deletes on those it has and on its own (every
        Secret delete it runs before any Job delete it runs, so no stalled Job delete there
        holds a Secret's revocation; and each Secret's delete again, after its Job's, after
        every Job delete it runs, so none stalled there holds a later Job's cancellation). The
        ended Jobs' owed write to the ledger (`owe_begin`) starts once the delete threads have
        (so it takes no thread slot a delete would have had) and before any delete runs on the
        calling thread, on a thread of its own, so no delete, stalled or not, holds it; when the
        delete threads took the last slots, its thread is tried again once the Secret deletes
        are, still before any ended Job is deleted (never run on the calling thread, where a
        database that does not answer would hold the deletes past the bounded wait). Once
        every Secret's delete has been tried (the running Jobs' deletes are not waited for), it
        is waited for a bounded time, and only then are those Jobs, which run nothing, deleted
        (again on those threads): a kernel that stops before counting them leaves them to the
        next sweep, never lost with the deleted Jobs. No ledger write ever holds a running
        Job's delete. Their labels are read only after the calling step returns, as for every
        Job seen to end.

        A launch retry can put back a Job's Secret between that Secret's delete and the Job's
        (while the outcomes are written, say): so once each Job's delete has been tried, its
        Secret is deleted again, whether the Job's delete (its ConfigMap's, say) succeeded or
        failed. A Secret that is gone already is no error, and nothing is read for it.

        An ended Job kept because no owed write could even start (no thread to be had) has
        its pods deleted, not the Job: one listed ended by a decided outcome may still have
        pods running, and the Job itself is what the retry writes owed before deleting it.

        Each delete is tried whatever the one before it did; the first error is raised once
        all are tried, so the cleanup still fails (and is retried). An ended Job its first
        Secret delete failed for is not deleted: it is retried whole. Its outcome, when the
        listing shows it ended, is still written owed and counted now: the cluster may expire
        the Job before the retry lists it again."""
        listed = self._inner.earlier_listed(item, dispatch)
        failed: list[Exception] = []
        lock = threading.Lock()

        def attempt(call: Callable[[str], None], name: str) -> bool:
            try:
                call(name)
                return True
            except Exception as error:
                with lock:
                    failed.append(error)
                return False

        deletes = _Deletes()

        def delete_revoked(name: str) -> None:
            attempt(self._inner.delete_job, name)
            # Whatever the Job's delete did: a Secret a launch retry put back goes too, on the
            # Secret lane, so no stalled Secret delete holds a Job-lane thread.
            # Submitted late: run on the calling thread, it goes after every Job delete still to
            # run there, so a stalled Secret delete again holds no later Job's cancellation.
            deletes.submit(
                _Deletes.SECRET,
                functools.partial(attempt, self._inner.delete_secret, name),
                late=True,
            )

        revoked: set[str] = set()

        def first(name: str) -> None:
            if attempt(self._inner.delete_secret, name):
                with lock:
                    revoked.add(name)

        ended = [(name, status) for name, status in listed if status is not None]
        finish: Callable[[], bool] | None = None
        unwritten = False
        try:
            # The delete threads start first: the owed writer never takes a thread slot a
            # Secret's revocation or a Job's cancellation would have had. Submitting runs no
            # delete here, so the owed write still starts before any delete run here.
            for name, status in listed:
                deletes.submit(_Deletes.SECRET, functools.partial(first, name))
                if status is None:  # running: cancelled at once, never behind a Secret delete
                    deletes.submit(_Deletes.JOB, functools.partial(delete_revoked, name))
            # The ended Jobs' owed write, on a thread of its own: no delete, stalled or not,
            # run here or on a thread, ever holds it; nor does it hold any delete.
            try:
                finish = self._telemetry.owe_begin(ended)
            except Exception:  # telemetry never fails the cleanup it watches
                log.exception("telemetry of the Jobs of %s", item)
            # Only the Secret deletes are waited for before the owed write is: a running Job's
            # delete (its ConfigMap's) that stalls on a Job thread holds no ended Job's outcome.
            # Running Jobs' deletes no Job thread serves (none could start) run here too, after
            # the Secret deletes run here: no stalled Job delete holds a Secret's revocation,
            # and the owed write, already under way, waits for none of them.
            deletes.wait(_Deletes.SECRET, serve=(_Deletes.JOB,))
            if finish is not None:
                try:
                    unwritten = not finish()
                except Exception:  # telemetry never fails the cleanup it watches
                    log.exception("telemetry of the Jobs of %s", item)
            for name, _ in ended:
                # No owed write could even start (no thread to be had): an ended Job is kept,
                # so its outcome is not left only in this process; the cleanup fails and its
                # retry writes it owed. Its pods are deleted now all the same: a Job listed
                # ended by a decided outcome (`FailureTarget`, `SuccessCriteriaMet`) may still
                # have pods running, and none may outlive the cleanup that cancels it.
                if unwritten:
                    deletes.submit(
                        _Deletes.JOB, functools.partial(attempt, self._inner.delete_pods, name)
                    )
                elif name in revoked:
                    deletes.submit(_Deletes.JOB, functools.partial(delete_revoked, name))
            deletes.wait()
        finally:
            deletes.close()
        if failed:
            raise failed[0]
        if unwritten and ended:
            raise RuntimeError(f"no thread for the owed outcomes of the Jobs of {item}")

    def delete_pods(self, name: str) -> None:
        self._inner.delete_pods(name)

    def earlier(self, item: str, dispatch: int) -> list[str]:
        return self._inner.earlier(item, dispatch)

    def earlier_listed(self, item: str, dispatch: int) -> list[tuple[str, JobStatus | None]]:
        return self._inner.earlier_listed(item, dispatch)

    def secret_minted(self, name: str) -> str | None:
        return self._inner.secret_minted(name)

    def refresh_secret(self, name: str, token: str, stamp: str) -> None:
        self._inner.refresh_secret(name, token, stamp)
