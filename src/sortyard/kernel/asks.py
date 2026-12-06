"""The open asks: every item a person must answer, who is asked and how much waits on it.

SY-DEC-040's I117 amendment, P4: every ask has an addressee, and what holds the most work is
asked first. An item asks while it is in a state its table gives the person owner (escalated).
It names who is asked, from SY-DEC-028's workspace roles in `ROUTE`'s order: the workspace's
operator first, and once the ask has gone unanswered for `REROUTE` the next role (admin) as
well. It carries its held count, how many items not ended wait on it through blocked_by links,
transitively, and their ids (`held`). The list of a project's open asks is ranked by that
count, most first, then by how long each has waited.

Delivery to a channel is not here (SY-DEC-034's notifier); until it ships the API's list is the
ask. Nothing here is read by the item workflow, so running workflows replay unchanged.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from psycopg.rows import dict_row

from sortyard.kernel.item import PERSON_OWNER
from sortyard.kernel.store import Conn

#: Who is asked, in order (SY-DEC-028's workspace roles).
ROUTE = ("operator", "admin")
#: How long an ask goes unanswered before the next role in the route is asked as well.
REROUTE = timedelta(hours=2)

# The ids of the items that wait on item `i` (columns workspace_id, id): every item not ended
# that is blocked by it, directly or through other items' blocked_by links. An ended item waits
# on nothing, and what waits only through it is not counted. Used as a correlated subquery.
HELD = (
    "WITH RECURSIVE behind (id) AS ("
    "    SELECT l.item_id FROM sortyard.item_link AS l JOIN sortyard.item AS h"
    "        ON (h.workspace_id, h.id) = (l.workspace_id, l.item_id)"
    "     WHERE l.workspace_id = i.workspace_id AND l.blocked_by = i.id"
    "       AND h.state_kind IS DISTINCT FROM 'terminal'"
    "    UNION"
    "    SELECT l.item_id FROM behind AS b JOIN sortyard.item_link AS l ON l.blocked_by = b.id"
    "      JOIN sortyard.item AS h ON (h.workspace_id, h.id) = (l.workspace_id, l.item_id)"
    "     WHERE l.workspace_id = i.workspace_id AND h.state_kind IS DISTINCT FROM 'terminal'"
    ") SELECT id FROM behind"
)


def asked(entered_at: datetime, now: datetime) -> list[str]:
    """The roles asked by `now` for an ask that opened at `entered_at`: the first in the route,
    and one more for every `REROUTE` it has gone unanswered."""
    waited = max(timedelta(0), now - entered_at)
    return list(ROUTE[: min(len(ROUTE), 1 + int(waited / REROUTE))])


def held(conn: Conn, tenant: str, item: str) -> list[str]:
    """The ids of the items not ended that wait on `item`, transitively, sorted."""
    rows = conn.execute(
        f"SELECT w.id FROM (SELECT %s::text AS workspace_id, %s::text AS id) AS i,"
        f" LATERAL ({HELD}) AS w ORDER BY w.id",
        (tenant, item),
    ).fetchall()
    return [row[0] for row in rows]


_OPEN = (
    "SELECT i.id, i.title, i.state, i.reason, i.entered_at,"
    f"      ARRAY(SELECT id FROM ({HELD}) AS w ORDER BY id) AS held_ids"
    " FROM sortyard.item AS i"
    " WHERE i.workspace_id = %s AND i.project_id = %s AND i.owner = %s"
    "   AND i.state_kind IS DISTINCT FROM 'terminal'"
)


def open_asks(
    conn: Conn, tenant: str, project: str, now: datetime | None = None
) -> list[dict[str, Any]]:
    """A project's open asks, the one most items wait on first, then the one asked longest ago
    (then by id); each with who is asked by now and the items held behind it."""
    with conn.cursor(row_factory=dict_row) as cursor:
        if now is None:
            now = cursor.execute("SELECT now() AS now").fetchone()["now"]  # type: ignore[index]
        rows = cursor.execute(_OPEN, (tenant, project, PERSON_OWNER)).fetchall()
    assert now is not None
    asks = [
        {
            "item_id": row["id"],
            "title": row["title"],
            "state": row["state"],
            "reason": row["reason"],
            "entered_at": row["entered_at"].isoformat(),
            "asked": asked(row["entered_at"], now),
            "held": len(row["held_ids"]),
            "held_ids": list(row["held_ids"]),
        }
        for row in rows
    ]
    order = {row["id"]: row["entered_at"] for row in rows}
    asks.sort(key=lambda ask: (-ask["held"], order[ask["item_id"]], ask["item_id"]))
    return asks
