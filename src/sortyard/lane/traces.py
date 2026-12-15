"""An item's trace, built once the item has ended (owner intent I123, the traces addendum).

Nothing here runs in the item workflow or its record step: tracing never holds a transition.
What a trace is built from is recorded as the kernel works, and sent by a loop of its own:

- the **stays** are the item's run rows and their Events, which the ledger writes anyway;
- each **worker Job attempt** (a dispatch's first Job and each credential failover `-fN`) is a
  row of `sortyard.trace_job` (migration 0027): `JobTraces.started` when the launcher creates
  it (its mode and the harness it runs with), `JobTraces.ended` once when the observer first
  sees it ended, before a failover or a cleanup can delete it. What it ended with is read off
  the worker's own result (`job_end`), before the workflow's policy reshapes it: the outcome
  (a typed `timed-out` for an agent the worker stopped at its limit, and for a Job Kubernetes
  ended at its deadline), the findings a review raised (a verify round's new ones only) and a
  fix answered, and the numbers of the result's `stats`;
- metric points (SY-DEC-036 item 13), when the kernel service has a meter, are recorded for
  the same parts once each has ended, so each stay, Job attempt and item is counted once:
  `sortyard.stay.duration` (a stay's seconds), `sortyard.job.count` and `sortyard.agent.tokens`
  (a Job attempt and its stats' tokens by kind), `sortyard.item.ended` (merged or not). The
  meter marks what it counted in a table of its own (`sortyard.metric_part_counted`, migration
  0044: the part's name, or `item`), so counting a part never marks its span sent: with a meter
  and no tracer no span is built, and a tracer configured later still sends every span. The
  meter gives each point its own window (`sortyard.telemetry.Meter`), not the part's times;
- `TraceExporter`, a loop of the kernel service beside the observer (and a last pass as the
  service stops), sends each span once it has ended, while its item still runs (lead decision
  2026-12-08, I123: SigNoz shows every finished stay and Job, with its counts, before the item
  ends). A stay has ended once the item left it; a Job attempt once the observer saw it end.
  Each is sent once (`sortyard.trace_part_sent`, migration 0031, written before the span is
  queued). When the item ends, the rest go with the root span `sortyard.item` (the workflow,
  merged or not), once (`sortyard.trace_sent`): its last stays, and each Job never seen to end,
  ended where its stay was last left: `timed-out` at the stay's limit, else `withdrawn` when the
  item did not merge, else `interrupted` (a request took its stay, and it was not observed
  again). Only a span sent once its item ended can say whether the item merged
  (`sortyard.item.merged`); the root always does. Before 0031 is applied, the trace is sent
  whole when the item ends, as before.

Every id is derived (`sortyard.kernel.trace_ids`): the trace from the workspace and the item, a
stay's span from its sequence, a Job's from its dispatch and attempt (its brief names it to
the Job), the root's from the item. Every write and read here is best effort: one that fails is
logged, and the kernel goes on.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any, Protocol

from psycopg.types.json import Jsonb

from sortyard.kernel import trace_ids as ids
from sortyard.kernel.item import ITEM_WORKFLOW
from sortyard.kernel.states import shipped
from sortyard.kernel.store import (
    Connect,
    counted_ready,
    parts_ready,
    pins_ready,
    traces_ready,
)
from sortyard.lane.jobs import FAILED, JobStatus

log = logging.getLogger("sortyard.lane.traces")

DEADLINE_REASON = "DeadlineExceeded"  # a Job Kubernetes ended at its activeDeadlineSeconds
RECENT = "1 day"  # items that ended before this (or before tracing) are not sent
PASS_ITEMS = 50
_OUTCOME = re.compile(r"[a-z][a-z-]{0,39}")
_FAILED = frozenset({"timed-out", "failed", "withdrawn"})


class Spans(Protocol):
    """Where finished spans go: `sortyard.telemetry.Tracer`, handed in by the kernel service
    (it holds the sender and the attribute rules, outside the counted kernel)."""

    def span(
        self,
        name: str,
        *,
        trace: str,
        span: str,
        start: datetime,
        end: datetime,
        attributes: Mapping[str, Any],
        parent: str | None = None,
        error: bool = False,
    ) -> None: ...


class Metrics(Protocol):
    """Where metric points go: `sortyard.telemetry.Meter`, handed in by the kernel service
    beside the tracer (SY-DEC-036 item 13), for the same reason."""

    def histogram(
        self, name: str, value: float, *, unit: str, attributes: Mapping[str, Any]
    ) -> None: ...

    def add(self, name: str, value: int, *, unit: str, attributes: Mapping[str, Any]) -> None: ...


class _NoSpans:
    """No tracer: no trace part is marked, and no span is built."""

    def span(self, name: str, **_: Any) -> None:
        return None


# Where each half marks the parts it sent: a span sent is not a part counted, and the other
# way round (`sortyard.metric_part_counted`, its item counted as the part `item`).
SPANS_SENT, PARTS_COUNTED = "sortyard.trace_part_sent", "sortyard.metric_part_counted"


# The token counts of a Job's stats, by the kind `sortyard.agent.tokens` names.
TOKENS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cache_read": "cache_read_tokens",
    "cache_write": "cache_write_tokens",
}


def job_end(status: JobStatus) -> tuple[str, dict[str, Any]]:
    """What an ended Job attempt ended with, read off its worker's own result: its outcome and
    its finding counts and stats (numbers only)."""
    try:
        said = json.loads(status.message) if status.message else {}
    except ValueError:
        said = {}
    result: Mapping[str, Any] = said if isinstance(said, dict) else {}
    outcome = result.get("outcome")
    if (status.phase == FAILED and status.reason == DEADLINE_REASON) or (
        outcome == "failed" and result.get("timeout") is True
    ):
        outcome = "timed-out"
    elif not isinstance(outcome, str) or not _OUTCOME.fullmatch(outcome):
        outcome = "failed"
    counts: dict[str, Any] = {}
    dropped = result.get("dropped")
    more = dropped if type(dropped) is int and dropped > 0 else 0
    if isinstance(result.get("new"), list):  # a verify round: what it raised anew
        counts["findings_raised"] = len(result["new"])
    elif outcome == "findings" and isinstance(result.get("findings"), list):
        counts["findings_raised"] = len(result["findings"]) + more
    answers = result.get("answers")
    codes = answers.get("codes") if isinstance(answers, Mapping) else None
    if isinstance(codes, str):
        counts["findings_answered"] = sum(1 for c in codes.split(",") if c and c != "-")
    return outcome, {**counts, "stats": ids.clean_stats(result.get("stats"))}


class JobTraces:
    """Records each worker Job attempt for its item's trace (`sortyard.trace_job`)."""

    def __init__(self, connect: Connect) -> None:
        self._connect = connect

    def started(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        attempt: int,
        job: str,
        facts: Mapping[str, Any],
    ) -> None:
        self._write(
            "INSERT INTO sortyard.trace_job"
            " (workspace_id, item_id, dispatch, attempt, job, facts)"
            " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (tenant, item, dispatch, attempt, job, Jsonb(dict(facts))),
        )

    def ended(self, tenant: str, item: str, dispatch: int, attempt: int, status: JobStatus) -> None:
        """The first end seen is kept; a later look changes nothing."""
        outcome, result = job_end(status)
        self._write(
            "UPDATE sortyard.trace_job SET ended_at = now(), outcome = %s, result = %s"
            " WHERE (workspace_id, item_id, dispatch, attempt) = (%s, %s, %s, %s)"
            " AND ended_at IS NULL",
            (outcome, Jsonb(result), tenant, item, dispatch, attempt),
        )

    def _write(self, query: str, args: tuple[Any, ...]) -> None:
        try:
            with self._connect() as conn:
                if traces_ready(conn):
                    conn.execute(query, args)
        except Exception as error:  # the trace loses a Job; the Job goes on
            log.warning("a Job of %s not kept for its trace: %s", args[1], type(error).__name__)


_ENDED = (  # items that ended with their trace not sent, the longest waiting first
    "SELECT i.workspace_id, i.id, i.entered_at FROM sortyard.item AS i"
    " WHERE i.state_kind = 'terminal' AND i.entered_at > now() - %s::interval"
    " AND NOT EXISTS (SELECT 1 FROM sortyard.trace_sent AS t"
    "   WHERE (t.workspace_id, t.item_id) = (i.workspace_id, i.id))"
    " ORDER BY i.entered_at LIMIT %s"
)
_ENDED_UNCOUNTED = (  # items that ended and the meter has not counted
    "SELECT i.workspace_id, i.id, i.entered_at FROM sortyard.item AS i"
    " WHERE i.state_kind = 'terminal' AND i.entered_at > now() - %s::interval"
    " AND NOT EXISTS (SELECT 1 FROM sortyard.metric_part_counted AS p"
    "   WHERE (p.workspace_id, p.item_id, p.part) = (i.workspace_id, i.id, 'item'))"
    " ORDER BY i.entered_at LIMIT %s"
)
_RUNNING = (  # items still running with a finished part not marked in the table {marks}
    "SELECT i.workspace_id, i.id, i.entered_at FROM sortyard.item AS i"
    " WHERE i.state_kind <> 'terminal' AND (EXISTS (SELECT 1 FROM sortyard.item_run AS r"
    "     WHERE (r.workspace_id, r.item_id) = (i.workspace_id, i.id)"
    "     AND r.sequence < (SELECT max(l.sequence) FROM sortyard.item_run AS l"
    "       WHERE (l.workspace_id, l.item_id) = (i.workspace_id, i.id))"
    "     AND NOT EXISTS (SELECT 1 FROM {marks} AS p"
    "       WHERE (p.workspace_id, p.item_id, p.part) = (i.workspace_id, i.id,"
    "         'stay:' || r.sequence)))"
    "   OR EXISTS (SELECT 1 FROM sortyard.trace_job AS j"
    "     WHERE (j.workspace_id, j.item_id) = (i.workspace_id, i.id) AND j.ended_at IS NOT NULL"
    "     AND NOT EXISTS (SELECT 1 FROM {marks} AS p"
    "       WHERE (p.workspace_id, p.item_id, p.part) = (i.workspace_id, i.id,"
    "         'job:' || j.dispatch || ':' || j.attempt))))"
    " ORDER BY i.entered_at LIMIT %s"
)
_RUNS = (
    "SELECT r.sequence, r.state, r.state_kind, r.owner, r.dispatch, r.entered_at, r.cause,"
    "       e.doc -> 'facts' ->> 'outcome', e.doc -> 'facts' -> 'lifecycle' ->> 'kind'"
    " FROM sortyard.item_run AS r LEFT JOIN sortyard.event AS e ON e.id = r.event_id"
    " WHERE r.workspace_id = %s AND r.item_id = %s ORDER BY r.sequence"
)
_JOBS = (
    "SELECT dispatch, attempt, started_at, facts, ended_at, outcome, result"
    " FROM sortyard.trace_job WHERE workspace_id = %s AND item_id = %s"
    " ORDER BY dispatch, attempt"
)


class TraceExporter:
    """Sends the trace of each item that has ended, once, to `tracer`, and the metric points
    of each stay, Job attempt and item that has ended, once, to `meter` (either may be None:
    that half is not built). Each half marks what it sent under its own names, so one never
    takes a part from the other: a span is marked sent only when it is queued for a tracer,
    a part counted only when its points are queued for a meter."""

    def __init__(
        self, tracer: Spans | None, connect: Connect, meter: Metrics | None = None
    ) -> None:
        self._traced = tracer is not None
        self._tracer: Spans = _NoSpans() if tracer is None else tracer
        self._connect, self._meter = connect, meter

    def run_pass(self) -> int:
        """One pass; how many items' traces were sent whole (their root span with them), or
        counted as ended by the meter. The finished parts of items still running are sent in
        the same pass."""
        sent = 0
        try:
            with self._connect() as conn:
                if not traces_ready(conn):
                    return 0
                ended, running, marks = [], [], []
                if self._traced:
                    ended += conn.execute(_ENDED, (RECENT, PASS_ITEMS)).fetchall()
                    marks += [SPANS_SENT] if parts_ready(conn) else []
                if self._meter is not None and counted_ready(conn):
                    ended += conn.execute(_ENDED_UNCOUNTED, (RECENT, PASS_ITEMS)).fetchall()
                    marks.append(PARTS_COUNTED)
                for table in marks:
                    query = _RUNNING.format(marks=table)
                    running += conn.execute(query, (PASS_ITEMS,)).fetchall()
        except Exception as error:
            log.warning("trace pass failed: %s", type(error).__name__)
            return 0
        for tenant, item in _each(ended):
            try:
                sent += self.send(str(tenant), str(item))
            except Exception as error:
                log.warning("the trace of %s not sent: %s", item, type(error).__name__)
        for tenant, item in _each(running):
            try:
                self.send_finished(str(tenant), str(item))
            except Exception as error:
                log.warning("spans of %s not sent: %s", item, type(error).__name__)
        return sent

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        while True:
            await asyncio.to_thread(self.run_pass)
            await sleep(interval)

    def send(self, tenant: str, item: str) -> int:
        """Build the item's spans, mark the trace sent (and the item counted), then queue the
        root and every span not sent before, and the points of every part not counted before
        (each at most once)."""
        return self._send(tenant, item, ended=True)

    def send_finished(self, tenant: str, item: str) -> int:
        """Queue the stays and Job attempts of a running item that have ended and were not sent
        or counted (each at most once); how many."""
        return self._send(tenant, item, ended=False)

    def _send(self, tenant: str, item: str, ended: bool) -> int:
        with self._connect() as conn:
            parted, counting = parts_ready(conn), counted_ready(conn)
            pinned = "s.definitions" if pins_ready(conn) else "NULL::jsonb"
            version = "p.table_record -> 'version'" if pins_ready(conn) else "NULL::jsonb"
            pin = (
                " LEFT JOIN sortyard.item_pin AS p"
                "   ON (p.workspace_id, p.item_id) = (i.workspace_id, i.id)"
                if pins_ready(conn)
                else ""
            )
            facts = conn.execute(
                f"SELECT i.risk_tier, s.lane, s.spec ? 'incident', {pinned}, {version}"
                " FROM sortyard.item AS i LEFT JOIN sortyard.item_spec AS s"
                "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
                f"{pin} WHERE i.workspace_id = %s AND i.id = %s",
                (tenant, item),
            ).fetchone()
            runs = conn.execute(_RUNS, (tenant, item)).fetchall()
            jobs = conn.execute(_JOBS, (tenant, item)).fetchall()
            if facts is None or not runs:
                return 0
            if not ended and runs[-1][2] == "terminal":
                return 0  # it ended since it was picked: its last spans go with its root
            rooted = counted_item = False
            if ended:  # each root marked once: the trace's, and the meter's count of the item
                rooted = self._traced and bool(
                    conn.execute(
                        "INSERT INTO sortyard.trace_sent (workspace_id, item_id)"
                        " VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (tenant, item),
                    ).rowcount
                )
                if self._meter is not None and counting:
                    counted_item = bool(_mark(conn, PARTS_COUNTED, tenant, item, ["item"]))
                if not (rooted or counted_item):
                    return 0
            parts = self._parts(runs, jobs, ended)
            spans: set[str] = set()
            if self._traced and (rooted or not ended):
                if parted:  # each part marked before it is queued: sent at most once
                    spans = _mark(conn, SPANS_SENT, tenant, item, sorted(parts))
                elif ended:  # before 0031: the trace goes whole, once, with its root
                    spans = parts
            counted: set[str] = set()
            if self._meter is not None and counting and (counted_item or not ended):
                counted = _mark(conn, PARTS_COUNTED, tenant, item, sorted(parts))
        self._spans(
            tenant,
            item,
            facts,
            runs,
            jobs,
            ended,
            spans,
            counted,
            rooted=rooted,
            counted_item=counted_item,
        )
        return int(rooted or counted_item) if ended else len(spans | counted)

    @staticmethod
    def _parts(runs: list[Any], jobs: list[Any], ended: bool) -> set[str]:
        """The parts of the trace that have ended: each stay the item has left, and each Job
        attempt seen to end (when the item has ended, every attempt). A running item's Job
        whose stay was not read yet (recorded after the stays were read) waits for a later
        pass, so it is never sent without its parent."""
        parts = {f"stay:{run[0]}" for run in runs[:-1]}
        read = {run[0] for run in runs}
        for dispatch, attempt, _started, _job, finished, _outcome, _result in jobs:
            if ended or (finished is not None and dispatch in read):
                parts.add(f"job:{dispatch}:{attempt}")
        return parts

    def _spans(
        self,
        tenant: str,
        item: str,
        facts: Any,
        runs: list[Any],
        jobs: list[Any],
        ended: bool,
        parts: set[str],
        counted: set[str] | None = None,
        *,
        rooted: bool | None = None,
        counted_item: bool | None = None,
    ) -> None:
        """Queue the span of each part in `parts`, and the points of each in `counted` (by
        default the same parts); the root with `rooted` and the item's count with
        `counted_item` (by default, once the item has ended)."""
        counted = parts if counted is None else counted
        rooted = ended if rooted is None else rooted
        counted_item = ended if counted_item is None else counted_item
        trace, root = ids.trace_id(tenant, item), ids.span_id(tenant, item, "workflow")
        merged = runs[-1][8] == "merged"
        table = (facts[3] or {}).get("state-table") if isinstance(facts[3], dict) else None
        common: dict[str, Any] = {
            "sortyard.workspace": tenant,
            "sortyard.item": item,
            # Known only once the item has ended: a span sent before then leaves it out.
            **({"sortyard.item.merged": merged} if ended else {}),
        }
        klass: dict[str, Any] = {
            **common,
            "sortyard.item.kind": "triage" if facts[2] else "change",
            "sortyard.item.risk_tier": facts[0],
            "sortyard.lane": facts[1],
            "sortyard.workflow.name": ITEM_WORKFLOW,
            # The table it pinned at admission; unpinned (admitted before pins), the image's.
            "sortyard.workflow.table_version": facts[4] if type(facts[4]) is int else _SHIPPED,
            "sortyard.workflow.definition_scope": (
                table.get("scope") if isinstance(table, dict) else "default"
            ),
            "sortyard.workflow.definition_version": (
                table.get("version") if isinstance(table, dict) else None
            ),
        }
        if rooted:
            self._root(trace, root, runs, klass, merged)
        if counted_item and self._meter is not None:  # the item is counted once
            self._meter.add(
                "sortyard.item.ended",
                1,
                unit="{item}",
                attributes={"merged": merged, "lane": facts[1]},
            )
        self._rest(tenant, item, trace, root, runs, jobs, parts, counted, common, klass, merged)

    def _root(
        self, trace: str, root: str, runs: list[Any], klass: dict[str, Any], merged: bool
    ) -> None:
        self._tracer.span(
            ITEM_WORKFLOW,
            trace=trace,
            span=root,
            start=runs[0][5],
            end=runs[-1][5],
            attributes={
                **klass,
                "sortyard.item.state": runs[-1][1],
                "sortyard.item.transitions": runs[-1][0],
            },
            error=not merged,
        )

    def _rest(
        self,
        tenant: str,
        item: str,
        trace: str,
        root: str,
        runs: list[Any],
        jobs: list[Any],
        parts: set[str],
        counted: set[str],
        common: dict[str, Any],
        klass: dict[str, Any],
        merged: bool,
    ) -> None:
        # sequence -> span id; the stay the item is in too, the parent of a Job that ended in it
        stays: dict[int, str] = {runs[-1][0]: ids.span_id(tenant, item, "stay", runs[-1][0])}
        left: dict[int, tuple[datetime, str]] = {}  # dispatch -> where and how its stay last ended
        for run, after in itertools.pairwise(runs):
            sequence, state, kind, owner, dispatch, entered, *_ = run
            stays[sequence] = ids.span_id(tenant, item, "stay", sequence)
            cause, outcome = after[6], after[7] if after[6] == "outcome" else None
            if dispatch is not None:
                left[dispatch] = (after[5], cause)
            if f"stay:{sequence}" in parts:
                self._tracer.span(
                    f"stay {state}",
                    trace=trace,
                    span=stays[sequence],
                    parent=root,
                    start=entered,
                    end=after[5],
                    attributes={
                        **common,
                        "sortyard.stay.state": state,
                        "sortyard.stay.kind": kind,
                        "sortyard.stay.owner": owner,
                        "sortyard.stay.sequence": sequence,
                        "sortyard.stay.dispatch": dispatch,
                        "sortyard.stay.cause": cause,
                        "sortyard.stay.outcome": outcome,
                        "sortyard.stay.next": after[1],
                    },
                    error=cause in ("limit", "owner-failed"),
                )
            if f"stay:{sequence}" in counted and self._meter is not None:
                self._meter.histogram(
                    "sortyard.stay.duration",
                    max(0.0, (after[5] - entered).total_seconds()),
                    unit="s",
                    attributes={
                        "state": state,
                        "outcome": outcome,
                        "cause": cause,
                        "lane": klass["sortyard.lane"],
                        "risk_tier": klass["sortyard.item.risk_tier"],
                    },
                )
        for dispatch, attempt, started, job, finished, outcome, result in jobs:
            part = f"job:{dispatch}:{attempt}"
            if part not in parts and part not in counted:
                continue
            stop, cause = left.get(dispatch, (runs[-1][5], ""))
            if outcome is None:  # never seen to end: ended where its stay was left
                timed = cause == "limit"
                outcome = "timed-out" if timed else "interrupted" if merged else "withdrawn"
            job, result = job or {}, result or {}
            attributes = {
                **klass,
                "sortyard.job.mode": job.get("mode"),
                "sortyard.job.dispatch": dispatch,
                "sortyard.job.attempt": attempt,
                "sortyard.job.outcome": outcome,
                "sortyard.job.findings_raised": result.get("findings_raised"),
                "sortyard.job.findings_answered": result.get("findings_answered"),
                **{f"sortyard.harness.{k}": job.get(k) for k in _HARNESS},
            }
            for key, value in ids.clean_stats(result.get("stats")).items():
                place = "harness" if key in _HARNESS_STATS else "agent"
                attributes[f"sortyard.{place}.{key}"] = value
            end = finished or stop
            if part in counted and self._meter is not None:
                self._job_points(job, outcome, result)
            if part not in parts:
                continue
            self._tracer.span(
                f"job {job.get('mode') or 'work'}",
                trace=trace,
                span=ids.span_id(tenant, item, "job", dispatch, attempt),
                parent=stays.get(dispatch, root),
                start=started,
                end=max(started, end),
                attributes=attributes,
                error=outcome in _FAILED,
            )

    def _job_points(
        self,
        job: Mapping[str, Any],
        outcome: str,
        result: Mapping[str, Any],
    ) -> None:
        """A Job attempt's points: one to `sortyard.job.count`, and its stats' token counts to
        `sortyard.agent.tokens` by kind (none without stats)."""
        assert self._meter is not None
        mode, provider, model = job.get("mode"), job.get("provider"), job.get("model")
        self._meter.add(
            "sortyard.job.count",
            1,
            unit="{job}",
            attributes={"mode": mode, "outcome": outcome, "provider": provider, "model": model},
        )
        stats = ids.clean_stats(result.get("stats"))
        for kind, key in TOKENS.items():
            if key in stats:
                self._meter.add(
                    "sortyard.agent.tokens",
                    stats[key],
                    unit="{token}",
                    attributes={"kind": kind, "provider": provider, "model": model, "mode": mode},
                )


def _mark(conn: Any, table: str, tenant: str, item: str, parts: list[str]) -> set[str]:
    """Mark `parts` of the item in `table` (spans sent, or parts counted); those that were not
    marked before."""
    return {
        str(row[0])
        for row in conn.execute(
            f"INSERT INTO {table} (workspace_id, item_id, part)"
            " SELECT %s, %s, unnest(%s::text[]) ON CONFLICT DO NOTHING RETURNING part",
            (tenant, item, parts),
        ).fetchall()
    }


def _each(rows: list[Any]) -> list[tuple[Any, Any]]:
    """The items of `rows` (workspace, item, entered), each once, the longest waiting first."""
    seen: dict[tuple[Any, Any], Any] = {}
    for tenant, item, entered in rows:
        seen.setdefault((tenant, item), entered)
    return sorted(seen, key=lambda key: seen[key])


_SHIPPED = shipped().version
_HARNESS = ("provider", "model", "effort", "limit_seconds", "agent_seconds")
_HARNESS_STATS = frozenset({"max_turns", "max_tool_calls", "agent_seconds"})
