"""The open asks: every item a person must answer, who is asked and how much waits on it.

SY-DEC-040's I117 amendment, P4: every ask has an addressee, and what holds the most work is asked
first. An item asks while it is in a state its table gives the person owner (escalated), from the
start of that stay (a stay a request interrupted and resumed is the same ask); an item waiting on
its lane's model capacity asks once the lane runtime escalated it to the operator, while that wait
lasts; an ended item asks once its Job cleanup was refused past its limit (the lane runtime
escalates it, and nothing on the item answers it). Those two open when their escalation was
appended. A queued item one of whose own blocked_by items ended withdrawn asks too (cause
`blocker-withdrawn`, naming those blockers), from when the first of them ended: only a merge clears
a link (sortyard.kernel.scheduler), so it would wait for ever, and a person relinks it (its inputs,
or a replacement admitted) or withdraws it, which closes the ask. A blocker ended withdrawn is
terminal and not in a merged state of its own pinned table (else the image's), as the scheduler
reads merged; only a direct blocker counts, so what waits on a withdrawn item through another one
waits on that one's ask. An
item the table withdrew because no attempt came closer to merging (cause `not-closer`,
SY-DEC-049) asks once, from when it ended until an item admitted to replace it answers it: a
person decides whether the work is worth asking for in another form. Each names who is asked,
from SY-DEC-028's workspace roles in `ROUTE`'s
order: the workspace's operator first, and once the ask has gone unanswered for `REROUTE` the next
role (admin) as well. It carries its held count, how many items of its project not ended wait on it
through blocked_by links, transitively (through any project's items), and their ids (`held`): what
an ask shows is read in the scope of its project, which the list's caller is admitted to. The list
of a project's open asks is ranked by that count, most first, then by how long each has waited.

An ask of an item in a state a person owns says who must act (`acting`, sortyard.kernel.policy
`acting`, by its recorded question's cause): `needs-intervention` for a hiccup of the factory
(unanswered-after-fix, unrelated-failure), `person-must-answer` for any other question. The other
asks name none.

Delivery to a channel is not here (SY-DEC-034's notifier); until it ships the API's list is the
ask. Nothing here is read by the item workflow, so running workflows replay unchanged.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg.rows import dict_row

from sortyard.kernel import policy as policies
from sortyard.kernel.item import OUTPUT_UNAVAILABLE, PERSON_OWNER
from sortyard.kernel.preflight import CAPACITY_NEED
from sortyard.kernel.states import NOT_CLOSER, merged_states
from sortyard.kernel.store import Conn, pins_ready

#: The cause of the ask of a queued item whose blocker ended withdrawn.
BLOCKER_WITHDRAWN = "blocker-withdrawn"
# The cause of the ask of an item its table withdrew on evidence is the review outcome that ended
# its last attempt (states.NOT_CLOSER).

#: Who is asked, in order (SY-DEC-028's workspace roles).
ROUTE = ("operator", "admin")
#: How long an ask goes unanswered before the next role in the route is asked as well.
REROUTE = timedelta(hours=2)


def _held(scope: str) -> str:
    """The ids of the items that wait on item `i` (columns workspace_id, id, project_id): every
    item not ended that is blocked by it, directly or through other items' blocked_by links. An
    ended item waits on nothing, and what waits only through it is not counted. Links are
    followed across the workspace, whatever project they pass through; `scope` limits the items
    given (SQL on `h`, an item). Used as a correlated subquery."""
    return (
        "WITH RECURSIVE behind (id) AS ("
        "    SELECT l.item_id FROM sortyard.item_link AS l JOIN sortyard.item AS h"
        "        ON (h.workspace_id, h.id) = (l.workspace_id, l.item_id)"
        "     WHERE l.workspace_id = i.workspace_id AND l.blocked_by = i.id"
        "       AND h.state_kind IS DISTINCT FROM 'terminal'"
        "    UNION"
        "    SELECT l.item_id FROM behind AS b JOIN sortyard.item_link AS l ON l.blocked_by = b.id"
        "      JOIN sortyard.item AS h ON (h.workspace_id, h.id) = (l.workspace_id, l.item_id)"
        "     WHERE l.workspace_id = i.workspace_id AND h.state_kind IS DISTINCT FROM 'terminal'"
        ") SELECT b.id FROM behind AS b JOIN sortyard.item AS h"
        "    ON (h.workspace_id, h.id) = (i.workspace_id, b.id)"
        f" WHERE {scope}"
    )


#: Across the workspace: the scheduler's order, which shows no one the ids.
HELD = _held("true")
#: The items of the item's project among them: what an ask shows, to a caller the project's
#: scope admits, so it names no item of another project. A link through another project's item
#: is still followed: what waits on the ask through it is counted and named, that item is not.
HELD_IN_PROJECT = _held("h.project_id = i.project_id")


def asked(entered_at: datetime, now: datetime) -> list[str]:
    """The roles asked by `now` for an ask that opened at `entered_at`: the first in the route,
    and one more for every `REROUTE` it has gone unanswered."""
    # Elapsed time, not wall-clock: two times in one zone subtract as wall-clock times, which
    # a daylight-saving change would put an hour out.
    waited = max(timedelta(0), now.astimezone(UTC) - entered_at.astimezone(UTC))
    return list(ROUTE[: min(len(ROUTE), 1 + int(waited / REROUTE))])


def resolver_of(detail: Any) -> str | None:
    """Who a person's stay is put to instead of the route: the lane's resolver, when the stay's
    question is a fault of the pipeline (cause output-unavailable, sy-red-carries-failure) whose
    detail names one. None otherwise: the route asks."""
    question = detail.get("question") if isinstance(detail, dict) else None
    if not isinstance(question, dict) or question.get("cause") != OUTPUT_UNAVAILABLE:
        return None
    said = question.get("detail")
    to = said.get("resolver") if isinstance(said, dict) else None
    return to if isinstance(to, str) and to else None


def acting_of(detail: Any) -> str:
    """Who must act on a person's ask (`policy.acting`): the question its stay recorded (the
    need "a different answer"), by its cause; a stay that recorded none is a person's answer."""
    question = detail.get("question") if isinstance(detail, dict) else None
    return policies.acting(question if isinstance(question, dict) else None)


def held(conn: Conn, tenant: str, item: str) -> list[str]:
    """The ids of the items of `item`'s project not ended that wait on it, transitively, sorted."""
    rows = conn.execute(
        f"SELECT w.id FROM sortyard.item AS i, LATERAL ({HELD_IN_PROJECT}) AS w"
        " WHERE i.workspace_id = %s AND i.id = %s ORDER BY w.id",
        (tenant, item),
    ).fetchall()
    return [row[0] for row in rows]


# A project's open asks, each with when it opened (`opened`) and what it holds:
# - an item in a state the person owns. The ask opened as the stay began: the first run of the
#   current run's dispatch, so a stay a request interrupted and resumed keeps its start.
# - an item waiting on its lane's model capacity, which the lane runtime escalated to the
#   operator during this stay (once per lane and reset, on the item that recorded it first):
#   opened when that escalation was appended.
# - an ended item whose Job cleanup was refused past its limit (the lane runtime's escalation,
#   which nothing later answers on the item): opened when that escalation was appended, which
#   is past the cleanup's grace, not when the item ended (the date the Event carries).
# - a queued item with a direct blocker that ended withdrawn (terminal, not merged): opened
#   when the first of them ended; it names them (`blockers`).
# - an item its table withdrew as no attempt came closer to merging (SY-DEC-049), which no item
#   replaces yet: opened when it ended.
# Each row carries its cause (`kind`: the blocker ask and that one have their own; the others' is
# their question's), the withdrawn blockers (none but for the blocker ask), and when its default
# answer applies (`deadline`: a person's stay's own; none for a stay with no limit and the others).
_OPEN = (
    "SELECT i.id, i.title, i.state, i.reason, i.entered_at AS stay,"
    "       COALESCE((SELECT o.entered_at FROM sortyard.item_run AS r JOIN sortyard.item_run AS o"
    "                   ON (o.workspace_id, o.item_id, o.sequence)"
    "                    = (r.workspace_id, r.item_id, r.dispatch)"
    "                  WHERE (r.workspace_id, r.item_id, r.sequence)"
    "                      = (i.workspace_id, i.id, i.sequence)), i.entered_at) AS opened,"
    f"      ARRAY(SELECT id FROM ({HELD_IN_PROJECT}) AS w ORDER BY id) AS held_ids,"
    "       (SELECT r.detail FROM sortyard.item_run AS r"
    "         WHERE (r.workspace_id, r.item_id, r.sequence)"
    "             = (i.workspace_id, i.id, i.sequence)) AS detail,"
    "       NULL::text AS kind, ARRAY[]::text[] AS blockers, true AS person,"
    "       (SELECT r.deadline FROM sortyard.item_run AS r"
    "         WHERE (r.workspace_id, r.item_id, r.sequence)"
    "             = (i.workspace_id, i.id, i.sequence)) AS deadline"
    " FROM sortyard.item AS i"
    " WHERE i.workspace_id = %(tenant)s AND i.project_id = %(project)s AND i.owner = %(person)s"
    "   AND i.state_kind IS DISTINCT FROM 'terminal'"
    " UNION ALL "
    "SELECT i.id, i.title, i.state, i.reason, i.entered_at, min(e.recorded_at),"
    f"      ARRAY(SELECT id FROM ({HELD_IN_PROJECT}) AS w ORDER BY id), NULL::jsonb,"
    "       NULL::text, ARRAY[]::text[], false, NULL::timestamptz"
    " FROM sortyard.item AS i JOIN sortyard.item_run AS r"
    "   ON (r.workspace_id, r.item_id, r.sequence) = (i.workspace_id, i.id, i.sequence)"
    " JOIN sortyard.event AS e"
    "   ON (e.workspace_id, e.object_kind, e.object_id) = (i.workspace_id, 'item', i.id)"
    " WHERE i.workspace_id = %(tenant)s AND i.project_id = %(project)s"
    "   AND i.state_kind = 'need' AND r.detail ->> 'need' = %(capacity)s"
    "   AND e.transition = 'escalation' AND e.doc -> 'facts' ->> 'need' = %(capacity)s"
    "   AND (e.doc ->> 'ts')::timestamptz >= r.entered_at"
    " GROUP BY i.workspace_id, i.id, i.project_id"
    " UNION ALL "
    "SELECT i.id, i.title, i.state, i.reason, i.entered_at, min(e.recorded_at),"
    f"      ARRAY(SELECT id FROM ({HELD_IN_PROJECT}) AS w ORDER BY id), NULL::jsonb,"
    "       NULL::text, ARRAY[]::text[], false, NULL::timestamptz"
    " FROM sortyard.item AS i JOIN sortyard.event AS e"
    "   ON (e.workspace_id, e.object_kind, e.object_id) = (i.workspace_id, 'item', i.id)"
    " WHERE i.workspace_id = %(tenant)s AND i.project_id = %(project)s"
    "   AND i.state_kind = 'terminal' AND e.transition = 'escalation'"
    "   AND e.doc -> 'facts' ? 'job_cleanup_refused'"
    " GROUP BY i.workspace_id, i.id, i.project_id"
    " UNION ALL "
    "SELECT i.id, i.title, i.state, i.reason, i.entered_at, min(b.entered_at),"
    f"      ARRAY(SELECT id FROM ({HELD_IN_PROJECT}) AS w ORDER BY id), NULL::jsonb,"
    "       %(withdrawn)s, array_agg(b.id ORDER BY b.id), false, NULL::timestamptz"
    " FROM sortyard.item AS i JOIN sortyard.item_link AS l"
    "   ON (l.workspace_id, l.item_id) = (i.workspace_id, i.id)"
    " JOIN sortyard.item AS b ON (b.workspace_id, b.id) = (l.workspace_id, l.blocked_by)"
    " LEFT JOIN sortyard.item_spec AS bs"
    "   ON (bs.workspace_id, bs.item_id) = (b.workspace_id, b.id)"
    " WHERE i.workspace_id = %(tenant)s AND i.project_id = %(project)s"
    "   AND i.state_kind = 'queue' AND b.state_kind = 'terminal'"
    "   AND NOT COALESCE(b.state = ANY({merged}), false)"
    " GROUP BY i.workspace_id, i.id, i.project_id"
    " UNION ALL "
    "SELECT i.id, i.title, i.state, i.reason, i.entered_at, i.entered_at,"
    f"      ARRAY(SELECT id FROM ({HELD_IN_PROJECT}) AS w ORDER BY id), NULL::jsonb,"
    "       %(not_closer)s, ARRAY[]::text[], false, NULL::timestamptz"
    " FROM sortyard.item AS i JOIN sortyard.item_run AS r"
    "   ON (r.workspace_id, r.item_id, r.sequence) = (i.workspace_id, i.id, i.sequence)"
    " JOIN sortyard.event AS e ON e.id = r.event_id"
    " WHERE i.workspace_id = %(tenant)s AND i.project_id = %(project)s"
    "   AND i.state_kind = 'terminal' AND r.detail ->> 'rule' = %(not_closer)s"
    "   AND e.doc -> 'facts' -> 'decision' ->> 'source' = 'table'"
    "   AND NOT EXISTS (SELECT 1 FROM sortyard.item_spec AS n"
    "                   WHERE n.workspace_id = i.workspace_id AND n.replaces = i.id)"
)


def _open(pinned: bool) -> str:
    """The open asks' query; a blocker's merged states are its pinned table's when items pin
    them, else the image's (as the scheduler reads them)."""
    merged = "COALESCE(bs.merged_states, %(merged)s)" if pinned else "%(merged)s"
    return _OPEN.replace("{merged}", merged)


def _values(tenant: str) -> dict[str, Any]:
    return {
        "tenant": tenant,
        "person": PERSON_OWNER,
        "capacity": CAPACITY_NEED,
        "merged": merged_states(),
        "withdrawn": BLOCKER_WITHDRAWN,
        "not_closer": NOT_CLOSER,
    }


def count_open(conn: Conn, tenant: str, projects: list[str]) -> dict[str, int]:
    """How many open asks each project has: of the one query that lists them, so a project
    counted at none has none to list."""
    listed = _open(pins_ready(conn)).replace("%(project)s", "p.id")
    rows = conn.execute(
        f"SELECT p.id, (SELECT count(*) FROM ({listed}) AS a)"
        " FROM unnest(%(projects)s::text[]) AS p (id)",
        {**_values(tenant), "projects": projects},
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def open_asks(
    conn: Conn, tenant: str, project: str, now: datetime | None = None
) -> list[dict[str, Any]]:
    """A project's open asks, the one most items wait on first, then the one asked longest ago
    (then by id); each with who is asked by now and the items held behind it."""
    with conn.cursor(row_factory=dict_row) as cursor:
        if now is None:
            now = cursor.execute("SELECT now() AS now").fetchone()["now"]  # type: ignore[index]
        values = {**_values(tenant), "project": project}
        rows = cursor.execute(_open(pins_ready(conn)), values).fetchall()
    assert now is not None
    asks = [
        {
            "item_id": row["id"],
            "title": row["title"],
            "state": row["state"],
            "reason": row["reason"],
            "entered_at": row["opened"].isoformat(),
            # The item's stay the ask was read in, by getItem's `entered_at`.
            "stay_entered_at": None if row["stay"] is None else row["stay"].isoformat(),
            # A fault of the pipeline is the lane's resolver's, not the route's.
            "asked": [to] if (to := resolver_of(row["detail"])) else asked(row["opened"], now),
            "held": len(row["held_ids"]),
            "held_ids": list(row["held_ids"]),
            "blockers": list(row["blockers"]),
            "deadline": None if row["deadline"] is None else row["deadline"].isoformat(),
            # The blocker ask's own cause; None for the others, whose cause is their question's.
            "cause": row["kind"],
            # Who must act on a person's ask, by its question's cause; other asks name none.
            **({"acting": acting_of(row["detail"])} if row["person"] else {}),
        }
        for row in rows
    ]
    order = {row["id"]: row["opened"] for row in rows}
    asks.sort(key=lambda ask: (-ask["held"], order[ask["item_id"]], ask["item_id"]))
    return asks
