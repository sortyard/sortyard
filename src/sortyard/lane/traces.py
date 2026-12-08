"""An item's trace, built from what the record step sees (owner intent I123, the traces addendum).

The item workflow stays free of I/O (it is replayed), so its spans are made on the recording
side: the runtime's record step (`sortyard.lane.runtime`) sees every transition, and a
transition is the end of the stay before it. When transition N is recorded for the first time,

- the stay N-1 it ends is one span (`stay <state>`): from when that stay was entered (its run
  row) to this transition, with its state, owner, dispatch, how it ended (cause, outcome) and
  where the item went;
- when that stay was a worker's (a build, a fix or a review), its Job dispatch is a span inside
  it (`job <mode>`): the Job's class (workflow name and table version, item kind, risk tier,
  lane), the harness it ran with (provider, model and effort from the Job's own record, its
  limit and agent seconds from its deadline), what the agent reported of its run (the worker
  result's `stats`, numbers only, each left out when not given) and how it ended (built, fixed,
  stuck, timed-out, failed..., findings raised and answered);
- when N enters a terminal state, the whole workflow is the trace's root span
  (`sortyard.item`), from the first transition to this one, merged or not.

Every id is derived (`sortyard.kernel.trace_ids`): the trace from the workspace and the item,
a stay's span from its sequence, a Job's from its dispatch (the brief names it to the Job), the
root's from the item; so the root can be the parent of spans sent long before it, and nothing is
kept in memory. A transition the step records again (a retried step) makes no span twice: whether
it was recorded before is read first. Every read here is best effort: one that fails, or a Job
already gone, leaves the span out, or the Job's facts out of it, and the record step goes on.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sortyard.kernel import trace_ids as ids
from sortyard.kernel.item import ITEM_WORKFLOW
from sortyard.kernel.store import WORKER_OWNERS, Connect, pins_ready
from sortyard.lane.jobs import Jobs
from sortyard.lane.worker import MODES, agent_seconds, job_name, made_with

log = logging.getLogger("sortyard.lane.traces")

# A stay that ended without an outcome its owner gave: its Job's outcome, by the cause.
_ENDED_BY = {"limit": "timed-out", "owner-failed": "failed"}
_FAILED = frozenset({"timed-out", "failed"})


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


@dataclass(frozen=True)
class Before:
    """What the record step reads before it records transition N for the first time."""

    facts: dict[str, Any]  # the item's class: workflow, kind, risk tier, lane
    left: dict[str, Any] | None  # the run row of the stay N-1 it ends, if any
    began: datetime | None  # when the item's first transition was entered (for the root)


class ItemTraces:
    """Spans of items, on `tracer`; `current` gives a dispatch's last Job (its failover)."""

    def __init__(
        self,
        tracer: Spans,
        connect: Connect,
        jobs: Jobs,
        current: Callable[[str], str],
    ) -> None:
        self._tracer, self._connect, self._jobs, self._current = tracer, connect, jobs, current

    def before(self, transition: Mapping[str, Any]) -> Before | None:
        """None when the transition was recorded already, or the item cannot be read."""
        tenant, item, sequence = transition["tenant"], transition["item"], transition["sequence"]
        try:
            with self._connect() as conn:
                pinned = "s.definitions" if pins_ready(conn) else "NULL::jsonb"
                row = conn.execute(
                    f"SELECT i.sequence, i.risk_tier, s.lane, s.spec ? 'incident', {pinned}"
                    " FROM sortyard.item AS i LEFT JOIN sortyard.item_spec AS s"
                    "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
                    " WHERE i.workspace_id = %s AND i.id = %s",
                    (tenant, item),
                ).fetchone()
                if row is None or (row[0] is not None and row[0] >= sequence):
                    return None
                runs = conn.execute(
                    "SELECT sequence, state, state_kind, owner, dispatch, entered_at"
                    " FROM sortyard.item_run WHERE workspace_id = %s AND item_id = %s"
                    " AND sequence IN (1, %s)",
                    (tenant, item, sequence - 1),
                ).fetchall()
        except Exception as error:
            log.warning("no spans for %s: %s", item, type(error).__name__)
            return None
        by = {run[0]: run for run in runs}
        table = (row[4] or {}).get("state-table") if isinstance(row[4], dict) else None
        facts = {
            "sortyard.workspace": tenant,
            "sortyard.item": item,
            "sortyard.item.kind": "triage" if row[3] else "change",
            "sortyard.item.risk_tier": row[1],
            "sortyard.lane": row[2],
            "sortyard.workflow.name": ITEM_WORKFLOW,
            "sortyard.workflow.table_version": transition.get("table_version"),
            **(
                {
                    "sortyard.workflow.definition_scope": table.get("scope"),
                    "sortyard.workflow.definition_version": table.get("version"),
                }
                if isinstance(table, dict)
                else {"sortyard.workflow.definition_scope": "default"}
            ),
        }
        left = None
        if (run := by.get(sequence - 1)) is not None:
            keys = ("sequence", "state", "state_kind", "owner", "dispatch", "entered_at")
            left = dict(zip(keys, run, strict=True))
        began = by[1][5] if 1 in by else None
        return Before(facts, left, began)

    def recorded(self, transition: Mapping[str, Any]) -> bool:
        """Whether the transition is recorded (after a record step that failed part way)."""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT sequence FROM sortyard.item WHERE workspace_id = %s AND id = %s",
                    (transition["tenant"], transition["item"]),
                ).fetchone()
        except Exception:
            return False
        return row is not None and row[0] is not None and row[0] >= transition["sequence"]

    def emit(self, transition: Mapping[str, Any], before: Before) -> None:
        """Queue the spans transition N ends: never raises."""
        try:
            self._emit(transition, before)
        except Exception as error:
            log.warning("spans of %s not made: %s", transition.get("item"), type(error).__name__)

    def _emit(self, transition: Mapping[str, Any], before: Before) -> None:
        tenant, item = str(transition["tenant"]), str(transition["item"])
        trace, root = ids.trace_id(tenant, item), ids.span_id(tenant, item, "workflow")
        now = datetime.fromisoformat(str(transition["entered_at"]))
        facts, left = before.facts, before.left
        cause = str(transition.get("cause") or "")
        outcome = transition.get("outcome") if cause == "outcome" else None
        if left is not None:
            stay = ids.span_id(tenant, item, "stay", left["sequence"])
            self._tracer.span(
                f"stay {left['state']}",
                trace=trace,
                span=stay,
                parent=root,
                start=left["entered_at"],
                end=now,
                attributes={
                    "sortyard.workspace": tenant,
                    "sortyard.item": item,
                    "sortyard.stay.state": left["state"],
                    "sortyard.stay.kind": left["state_kind"],
                    "sortyard.stay.owner": left["owner"],
                    "sortyard.stay.sequence": left["sequence"],
                    "sortyard.stay.dispatch": left["dispatch"],
                    "sortyard.stay.cause": cause,
                    "sortyard.stay.outcome": outcome,
                    "sortyard.stay.next": transition.get("state"),
                    "sortyard.item.merged": transition.get("lifecycle") == "merged",
                },
                error=cause in _ENDED_BY,
            )
            # A stay a request interrupted is resumed: its Job runs on, and ends with it later.
            if left["owner"] in WORKER_OWNERS and cause != "request":
                self._job(transition, before, stay, now)
        if transition.get("state_kind") == "terminal":
            merged = transition.get("lifecycle") == "merged"
            self._tracer.span(
                ITEM_WORKFLOW,
                trace=trace,
                span=root,
                start=before.began or now,
                end=now,
                attributes={
                    **facts,
                    "sortyard.item.state": transition.get("state"),
                    "sortyard.item.merged": merged,
                    "sortyard.item.transitions": transition.get("sequence"),
                },
                error=not merged,
            )

    def _job(self, transition: Mapping[str, Any], before: Before, stay: str, now: datetime) -> None:
        left = before.left
        assert left is not None
        tenant, item = str(transition["tenant"]), str(transition["item"])
        dispatch = left["dispatch"]
        cause = str(transition.get("cause") or "")
        if cause == "outcome":
            outcome = transition.get("outcome")
        elif cause == "limit" and transition.get("ended"):  # the Job ended with no result
            outcome = "failed"
        else:
            outcome = _ENDED_BY.get(cause, cause)
        detail = transition.get("detail") if cause == "outcome" else None
        detail = detail if isinstance(detail, Mapping) else {}
        attributes: dict[str, Any] = {
            **before.facts,
            "sortyard.job.mode": MODES.get(str(left["state"]), str(left["owner"])),
            "sortyard.job.dispatch": dispatch,
            "sortyard.job.outcome": outcome,
            "sortyard.job.findings_raised": _raised(detail, outcome),
            "sortyard.job.findings_answered": _answered(detail),
        }
        start, end = left["entered_at"], now
        try:
            name = self._current(job_name(tenant, item, int(dispatch)))
            job = self._jobs.get(name)
            status = self._jobs.status(name) if job is not None else None
        except Exception as error:  # the Job's facts are left out; the span is still made
            log.warning("the Job of %s (dispatch %s): %s", item, dispatch, type(error).__name__)
            job = status = None
        if job is not None:
            made = made_with(job)
            attributes |= {
                "sortyard.harness.provider": made.get("provider"),
                "sortyard.harness.model": made.get("model"),
                "sortyard.harness.effort": made.get("effort"),
            }
            deadline = (job.get("spec") or {}).get("activeDeadlineSeconds")
            if type(deadline) is int:
                attributes["sortyard.harness.limit_seconds"] = deadline
                attributes["sortyard.harness.agent_seconds"] = agent_seconds(deadline)
            ran = job.get("status") or {}
            start = _when(ran.get("startTime")) or start
            end = _when(ran.get("completionTime")) or end
        if status is not None and status.message:
            try:
                said = json.loads(status.message)
            except ValueError:
                said = None
            stats = ids.clean_stats(said.get("stats") if isinstance(said, dict) else None)
            for key, value in stats.items():
                place = "harness" if key.startswith("max_") else "agent"
                attributes[f"sortyard.{place}.{key}"] = value
        self._tracer.span(
            f"job {attributes['sortyard.job.mode']}",
            trace=ids.trace_id(tenant, item),
            span=ids.span_id(tenant, item, "job", int(dispatch)),
            parent=stay,
            start=start,
            end=max(start, end),
            attributes=attributes,
            error=outcome in _FAILED,
        )


def _raised(detail: Mapping[str, Any], outcome: Any) -> int | None:
    """The findings a review raised: those it carried, and those it dropped for room."""
    if outcome != "findings" or not isinstance(detail.get("findings"), list):
        return None
    dropped = detail.get("dropped")
    return len(detail["findings"]) + (dropped if type(dropped) is int and dropped > 0 else 0)


def _answered(detail: Mapping[str, Any]) -> int | None:
    """The findings a fix answered (SY-DEC-043): its answer codes that are not "-"."""
    answers = detail.get("answers")
    codes = answers.get("codes") if isinstance(answers, Mapping) else None
    if not isinstance(codes, str):
        return None
    return sum(1 for code in codes.split(",") if code and code != "-")


def _when(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
