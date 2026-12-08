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
- `TraceExporter`, a loop of the kernel service beside the observer (and a last pass as the
  service stops), sends each item that has ended, once (`sortyard.trace_sent`, written before its
  spans are queued): the root span `sortyard.item` (the workflow, merged or not), a span per
  stay under it, and a span per Job attempt under the stay of its dispatch. A Job never seen to
  end is ended where its stay was last left: `timed-out` at the stay's limit, else `withdrawn`
  when the item did not merge, else `interrupted` (a request took its stay, and it was not
  observed again). Since the item has ended, every span carries whether it
  merged. The cost: an item's trace reaches the collector when the item ends, not before.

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
from sortyard.kernel.store import Connect, pins_ready, traces_ready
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


_ENDED = (
    "SELECT i.workspace_id, i.id FROM sortyard.item AS i"
    " WHERE i.state_kind = 'terminal' AND i.entered_at > now() - %s::interval"
    " AND NOT EXISTS (SELECT 1 FROM sortyard.trace_sent AS t"
    "   WHERE (t.workspace_id, t.item_id) = (i.workspace_id, i.id))"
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
    """Sends the trace of each item that has ended, once, to `tracer`."""

    def __init__(self, tracer: Spans, connect: Connect) -> None:
        self._tracer, self._connect = tracer, connect

    def run_pass(self) -> int:
        """One pass; how many items' traces were sent."""
        sent = 0
        try:
            with self._connect() as conn:
                if not traces_ready(conn):
                    return 0
                ended = conn.execute(_ENDED, (RECENT, PASS_ITEMS)).fetchall()
        except Exception as error:
            log.warning("trace pass failed: %s", type(error).__name__)
            return 0
        for tenant, item in ended:
            try:
                sent += self.send(str(tenant), str(item))
            except Exception as error:
                log.warning("the trace of %s not sent: %s", item, type(error).__name__)
        return sent

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        while True:
            await asyncio.to_thread(self.run_pass)
            await sleep(interval)

    def send(self, tenant: str, item: str) -> int:
        """Build the item's spans, mark the trace sent, then queue them (at most once)."""
        with self._connect() as conn:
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
            marked = conn.execute(
                "INSERT INTO sortyard.trace_sent (workspace_id, item_id) VALUES (%s, %s)"
                " ON CONFLICT DO NOTHING",
                (tenant, item),
            ).rowcount
        if not marked or facts is None or not runs:
            return 0
        self._spans(tenant, item, facts, runs, jobs)
        return 1

    def _spans(self, tenant: str, item: str, facts: Any, runs: list[Any], jobs: list[Any]) -> None:
        trace, root = ids.trace_id(tenant, item), ids.span_id(tenant, item, "workflow")
        merged = runs[-1][8] == "merged"
        table = (facts[3] or {}).get("state-table") if isinstance(facts[3], dict) else None
        common: dict[str, Any] = {
            "sortyard.workspace": tenant,
            "sortyard.item": item,
            "sortyard.item.merged": merged,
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
        stays: dict[int, str] = {}  # sequence -> span id
        left: dict[int, tuple[datetime, str]] = {}  # dispatch -> where and how its stay last ended
        for run, after in itertools.pairwise(runs):
            sequence, state, kind, owner, dispatch, entered, *_ = run
            stays[sequence] = ids.span_id(tenant, item, "stay", sequence)
            cause, outcome = after[6], after[7] if after[6] == "outcome" else None
            if dispatch is not None:
                left[dispatch] = (after[5], cause)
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
        for dispatch, attempt, started, job, ended, outcome, result in jobs:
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
            end = ended or stop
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


_SHIPPED = shipped().version
_HARNESS = ("provider", "model", "effort", "limit_seconds", "agent_seconds")
_HARNESS_STATS = frozenset({"max_turns", "max_tool_calls", "agent_seconds"})
