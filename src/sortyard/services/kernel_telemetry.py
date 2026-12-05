"""What the kernel service exports (SY-DEC-036 item 13): its metrics and the spans of each stay.

Not kernel (SY-DEC-010): the kernel's own packages stay as they are, and the service wraps what
it hands the engine and the observer, so every series is a projection of what the kernel
records anyway.

Metrics (`sortyard.telemetry`, Prometheus text at `/metrics`), labelled by project and lane:

  sortyard_item_transitions_total{project,lane,from_state,state,cause}
      every recorded transition, counted once: a record step the engine retries after it
      landed counts nothing (the item row's sequence says it landed);
  sortyard_item_state_seconds{project,lane,state}
      time in state: how long the item stayed in the state it left, observed at the transition;
  sortyard_owner_calls_total{project,lane,state,owner,result}
      the operations: each owner call (`answered` with an outcome, `open` without one, or
      `error`); looks of the observer are the same calls and count as owner `look:<owner>`;
  sortyard_dispatches_total{project,lane,stage}
      worker Jobs created (stage: the state the item was dispatched in);
  sortyard_job_outcomes_total{project,lane,stage,outcome,reason}
      each worker Job seen to end, once: `succeeded` or `failed`, with the reason the cluster
      gave (`DeadlineExceeded`, `BackoffLimitExceeded`, ...).

Spans (OTLP, when a collector is configured): one per stay, from entering a state to leaving
it, all of an item's stays in one trace whose id is fixed by the tenant and the item.
"""

from __future__ import annotations

import contextvars
import functools
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sortyard.kernel.item import Owner, Payload, Record
from sortyard.kernel.observer import Look
from sortyard.kernel.store import Conn
from sortyard.lane.jobs import RUNNING, JobStatus
from sortyard.lane.jobs import Jobs as JobsPort
from sortyard.lane.runtime import Runtime
from sortyard.telemetry import STATE_BUCKETS, Registry, Tracer, span_id, trace_id

log = logging.getLogger(__name__)

UNKNOWN = "unknown"
SERVICE = "sortyard-kernel"
_REMEMBERED = 10_000  # job names whose end was counted, kept to count each once

# The stay an owner or a look is answering, for the jobs port it calls.
_STAY: contextvars.ContextVar[Payload | None] = contextvars.ContextVar("stay", default=None)


@dataclass(frozen=True)
class Where:
    project: str
    lane: str


class KernelTelemetry:
    def __init__(self, registry: Registry | None = None, tracer: Tracer | None = None) -> None:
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
        self._lock = threading.Lock()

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
            token = _STAY.set({**stay, "_connect": connect})
            result = "error"
            try:
                reply = call(stay)
                result = "open" if reply is None else "answered"
                return reply
            finally:
                _STAY.reset(token)
                self._count_call(name, stay, result, connect)

        return wrapped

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
            tenant, item = str(transition["tenant"]), str(transition["item"])
            try:
                with connect() as conn:
                    before = conn.execute(
                        "SELECT sequence, entered_at FROM sortyard.item"
                        " WHERE workspace_id = %s AND id = %s",
                        (tenant, item),
                    ).fetchone()
            except Exception:  # the record step says what is wrong with the database
                before = None
            record(transition)
            if before is None or before[0] != int(transition["sequence"]) - 1:
                return  # recorded before this call (a retried step): counted then
            try:
                self._transition(transition, before[1], self.where(connect, tenant, item))
            except Exception:  # telemetry never fails the step it watches
                log.exception("telemetry of %s %s", tenant, item)

        return wrapped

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
        entered = datetime.fromisoformat(str(transition["entered_at"]))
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
        return _CountedJobs(jobs, self)

    def _stay_labels(self) -> tuple[Where, str] | None:
        stay = _STAY.get()
        if stay is None:
            return None
        connect = stay["_connect"]
        try:
            where = self.where(connect, str(stay["tenant"]), str(stay["item"]))
        except Exception:
            where = Where(UNKNOWN, UNKNOWN)
        return where, str(stay.get("state"))

    def launched(self) -> None:
        if (labels := self._stay_labels()) is not None:
            where, stage = labels
            self.dispatches.inc(project=where.project, lane=where.lane, stage=stage)

    def ended(self, name: str, status: JobStatus) -> None:
        with self._lock:
            if name in self._ended:
                return
            self._ended[name] = None
            while len(self._ended) > _REMEMBERED:
                self._ended.popitem(last=False)
        where, stage = self._stay_labels() or (Where(UNKNOWN, UNKNOWN), UNKNOWN)
        self.job_outcomes.inc(
            project=where.project,
            lane=where.lane,
            stage=stage,
            outcome=status.phase.lower(),
            reason=status.reason or UNKNOWN,
        )


class _CountedJobs:
    """The jobs port, counting each Job created and each Job seen to end."""

    def __init__(self, inner: JobsPort, telemetry: KernelTelemetry) -> None:
        self._inner, self._telemetry = inner, telemetry

    def launch(
        self, job: Mapping[str, Any], *, brief: Any, token: Callable[[], str], stamp: str
    ) -> bool:
        created = self._inner.launch(job, brief=brief, token=token, stamp=stamp)
        if created:
            self._telemetry.launched()
        return created

    def get(self, name: str) -> Mapping[str, Any] | None:
        return self._inner.get(name)

    def status(self, name: str) -> JobStatus | None:
        status = self._inner.status(name)
        if status is not None and status.phase != RUNNING:
            self._telemetry.ended(name, status)
        return status

    def delete_secret(self, name: str) -> None:
        self._inner.delete_secret(name)

    def delete(self, name: str) -> None:
        self._inner.delete(name)

    def delete_earlier(self, item: str, dispatch: int) -> None:
        self._inner.delete_earlier(item, dispatch)

    def secret_minted(self, name: str) -> str | None:
        return self._inner.secret_minted(name)

    def refresh_secret(self, name: str, token: str, stamp: str) -> None:
        self._inner.refresh_secret(name, token, stamp)
