"""The notification outbox (SY-DEC-042 (5).6): reads and drains of sortyard.notify_outbox.

A row is written by the ledger's transition function (migration 0045) in the same transaction
as the ledger Event that enters a person-owned state; it names only (kind, item, seq, state).
Later entries read and drain it here: `undrained` lists what is waiting, `drain` marks one row
(`prepared` when its notifications are prepared), and `drain_ended` is the terminal drain: every
undrained row whose logical stay is no longer open is drained `drained_ended`.

A row's stay is open while it is the item's newest outbox row and the item is in the row's
state, or in a decision-kind state entered from the row's state (a pass that may still resume
it). Otherwise it has ended.
"""

from __future__ import annotations

from typing import Any, Literal

from psycopg.rows import dict_row

DrainedAs = Literal["prepared", "drained_ended"]
DRAINED_AS: tuple[str, ...] = ("prepared", "drained_ended")

_COLUMNS = "workspace_id, item_id, seq, kind, state, written_at"


def undrained(conn: Any, workspace: str) -> list[dict[str, Any]]:
    """The workspace's rows not yet drained, oldest seq first."""
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            f"SELECT {_COLUMNS} FROM sortyard.notify_outbox"
            " WHERE workspace_id = %s AND drained_at IS NULL ORDER BY seq",
            [workspace],
        ).fetchall()
    return list(rows)


def drain(conn: Any, workspace: str, item: str, seq: int, drained_as: DrainedAs) -> bool:
    """Mark one row drained as `drained_as`. Idempotent: a row already drained is left as it
    is. True when this call drained it."""
    if drained_as not in DRAINED_AS:
        raise ValueError(f"drained_as is one of {DRAINED_AS}, not {drained_as!r}")
    row = conn.execute(
        "UPDATE sortyard.notify_outbox SET drained_at = clock_timestamp(), drained_as = %s"
        " WHERE workspace_id = %s AND item_id = %s AND seq = %s AND drained_at IS NULL"
        " RETURNING seq",
        [drained_as, workspace, item, seq],
    ).fetchone()
    return row is not None


# A row's stay is open while it is its item's newest row and the item is in its state, or in a
# decision pass (state_kind `decision`) entered from its state.
_ENDED = """
UPDATE sortyard.notify_outbox AS o
   SET drained_at = clock_timestamp(), drained_as = 'drained_ended'
 WHERE o.drained_at IS NULL
   AND NOT EXISTS (
       SELECT 1 FROM sortyard.item AS i
         LEFT JOIN sortyard.item_run AS r
           ON r.workspace_id = i.workspace_id AND r.item_id = i.id AND r.sequence = i.sequence
        WHERE i.workspace_id = o.workspace_id AND i.id = o.item_id
          AND NOT EXISTS (
              SELECT 1 FROM sortyard.notify_outbox AS later
               WHERE later.workspace_id = o.workspace_id AND later.item_id = o.item_id
                 AND later.seq > o.seq)
          AND (i.state = o.state
               OR (i.state_kind = 'decision' AND r.from_state = o.state)))
"""


def drain_ended(conn: Any) -> int:
    """Drain `drained_ended` every undrained row (of any workspace) whose stay has ended; the
    count drained."""
    return int(conn.execute(_ENDED).rowcount or 0)
