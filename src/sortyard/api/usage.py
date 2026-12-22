"""What each project's Jobs used in a period (sy-usage-totals, owner intent I99): `getUsage`.

A finished stay keeps the stats its worker Job reported (`detail.stats` of sortyard.item_run,
sortyard.kernel.item.JOB_STATS). getUsage adds them up on the call, per project and stage, over
the stays that ended in [from, to); nothing is stored. A stage is the state the stay was in
(`building`, `reviewing`, ...), and only the stays of the owners that run worker Jobs count: a
wait, a check or a merge has no Job, so it is no stage without stats.

A stay that a request interrupted and a decision resumed is several runs of one dispatch, and
one Job: it ends with the last of them, so the earlier ones are not counted. While the decision
on the request is pending the stay may still resume, so it has not ended: none of its runs is
counted until the decision is made (the rule sortyard.stats_on_stay keeps, migration 0059).
"""

from __future__ import annotations

import re
from datetime import datetime

from psycopg.rows import dict_row

from sortyard.api import store
from sortyard.api.handlers import Reply, Request, handles, in_project_scope
from sortyard.kernel import admission, states
from sortyard.report.exit_report import cutoff

#: The owners whose stays run worker Jobs (sortyard.lane.worker's launchers).
JOB_OWNERS = (
    states.EXECUTOR_OWNER,
    states.REVIEWER_OWNER,
    admission.SPEC_OWNER,
    admission.DESIGNER_OWNER,
    admission.DESIGN_REVIEWER_OWNER,
    states.AUTHOR_OWNER,
    states.DELIVERY_REVIEWER_OWNER,
)
#: The stats added up, each under its own name.
SUMMED = (
    "duration_ms",
    "turns",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)

_USAGE = (
    "SELECT i.project_id, r.state AS stage,"
    " count(r.detail -> 'stats') AS jobs, "
    + ", ".join(
        f"coalesce(sum((r.detail -> 'stats' ->> '{name}')::numeric), 0) AS {name}"
        for name in SUMMED
    )
    + ", count(*) - count(r.detail -> 'stats') AS stays_without_stats"
    " FROM sortyard.item_run AS r"
    " JOIN sortyard.item AS i ON (i.workspace_id, i.id) = (r.workspace_id, r.item_id)"
    " WHERE r.workspace_id = %(ws)s AND r.owner = ANY(%(owners)s)"
    "   AND r.left_at >= %(from)s AND r.left_at < %(to)s"
    "   AND (%(project)s::text IS NULL OR i.project_id = %(project)s)"
    "   AND NOT EXISTS (SELECT 1 FROM sortyard.item_run AS n"
    "     WHERE n.workspace_id = r.workspace_id AND n.item_id = r.item_id"
    "       AND n.dispatch = r.dispatch AND n.sequence > r.sequence)"
    "   AND NOT EXISTS (SELECT 1 FROM sortyard.item_run AS d"
    "     WHERE d.workspace_id = r.workspace_id AND d.item_id = r.item_id"
    "       AND d.sequence = r.sequence + 1 AND d.left_at IS NULL"
    "       AND d.cause = 'request' AND d.state_kind = 'decision')"
    " GROUP BY i.project_id, r.state ORDER BY i.project_id, r.state"
)


#: The fraction of a second of a bound `cutoff` takes.
_FRACTION = re.compile(r"\.(\d+)")


def _bound(req: Request, name: str) -> tuple[datetime, tuple[datetime, str]]:
    """A bound at the ledger's precision (`cutoff`, for the query), and the instant exactly as
    asked, to compare: its whole second, then its fraction's digits (without the zeros that end
    them, digits compare as the fractions do)."""
    asked = req.query.get(name, "")
    try:
        bound = cutoff(asked)
        fraction = _FRACTION.search(asked)
        digits = fraction[1].rstrip("0") if fraction else ""
        return bound, (cutoff(_FRACTION.sub("", asked)), digits)
    except ValueError:
        raise store.bad_request(f"{name} is required: an ISO 8601 time with its offset") from None


@handles("getUsage")
def get_usage(req: Request) -> Reply:
    """Per project and stage, the summed stats of the stays that ended in [from, to), and how
    many of them had none. A project-confined caller reads its own project only."""
    if "project_id" in req.blank:
        raise store.bad_request("project_id may not be empty")
    project_id = req.query.get("project_id", req.principal.project_id)
    in_project_scope(req.principal, project_id)
    (start, asked_start), (end, asked_end) = _bound(req, "from"), _bound(req, "to")
    if asked_end <= asked_start:
        raise store.bad_request("to is after from")
    args = {
        "ws": req.workspace_id,
        "owners": list(JOB_OWNERS),
        "from": start,
        "to": end,
        "project": project_id,
    }
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(_USAGE, args).fetchall()
    items = [{**row, **{name: int(row[name]) for name in SUMMED}} for row in rows]
    return Reply(200, {"from": start.isoformat(), "to": end.isoformat(), "items": items})
