"""The Event Ledger read through the API (SY-DEC-042 (5).2): `listEvents` and `streamEvents`.

Both read `sortyard.event` of the caller's workspace in `seq` order, filtered by the spec's
declared parameters (`object_kind`, `object_id`, `actor_id`, `transition`, `after_seq`); each
Event is served as its stored document, which carries its `seq` (event.schema.json). Both are
workspace-wide reads: a project-confined token is refused (403 project_scope).

`listEvents` pages by ledger position: its cursor names the last `seq` a page returned, so a
page never repeats an Event of an earlier one.

`streamEvents` is answered by the API service (`sortyard.services.api`) as server-sent events:
the handler checks the request and fixes where the stream starts (after the `Last-Event-ID`
header, else after `after_seq`, else at the ledger's end as committed when it opened); the
service then follows the ledger with `Follower`, one short autocommit read at a time (no
transaction is held open between reads), and writes one frame per Event, `id:` its seq and
`data:` the Event JSON, with a keep-alive comment line when idle.

Ledger positions come from an identity column: they are not gapless (an aborted or
conflicting append consumes one) and a lower seq can commit after a higher one. The follower
therefore never steps past a position it has not seen until that position is settled: no
transaction that was in progress when the gap was first seen is still in progress (it either
committed, so the Event is now read, or it never will). A client that resumes from the last id
it received thus misses nothing and is sent nothing twice. A gap still open after
`GAP_LIMIT_SECONDS` (a transaction left open that long) is stepped past, so a stuck session
cannot stall every stream.
"""

from __future__ import annotations

import base64
import binascii
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sortyard.api import store
from sortyard.api.handlers import Reply, Request, handles, workspace_wide
from sortyard.api.store import Conn, Doc

EVENT_STREAM = "text/event-stream"
#: Seconds between two keep-alive comments on an idle stream.
KEEPALIVE_SECONDS = 15.0
#: Seconds between two reads of the ledger while a stream follows it.
POLL_SECONDS = 0.25
#: A gap in the ledger's positions is never stepped past sooner than this after it was seen:
#: a transaction may hold its position for a moment before it has a transaction id.
GAP_SETTLE_SECONDS = 1.0
#: A gap is stepped past after this long whatever is still in progress.
GAP_LIMIT_SECONDS = 300.0
#: Rows read per look at the ledger.
BATCH = 500

#: The filters the spec declares on both operations, by query parameter: the SQL each keeps.
_FILTERS = {
    "object_kind": "e.object_kind = %s",
    "object_id": "e.object_id = %s",
    "actor_id": "e.doc -> 'actor' ->> 'id' = %s",
    "transition": "e.transition = %s",
}


def _position(raw: str, name: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise store.bad_request(f"{name} must be a non-negative integer, not {raw!r}") from None
    if value < 0 or str(value) != raw.strip():
        raise store.bad_request(f"{name} must be a non-negative integer, not {raw!r}")
    return value


def _filters(req: Request) -> tuple[str, list[Any]]:
    clauses, args = [], []
    for name, clause in _FILTERS.items():
        value = req.query.get(name)
        if value is not None:
            clauses.append(clause)
            args.append(value)
    return " AND ".join(clauses) or "TRUE", args


def _cursor(seq: int) -> str:
    return base64.urlsafe_b64encode(f"s:{seq}".encode()).decode()


def _after_cursor(raw: str) -> int:
    try:
        kind, _, value = base64.urlsafe_b64decode(raw.encode()).decode().partition(":")
        if kind != "s":
            raise ValueError(kind)
        return _position(value, "cursor")
    except (ValueError, binascii.Error, UnicodeDecodeError, store.ApiError):
        raise store.bad_request("cursor is not one this API issued") from None


@handles("listEvents")
def list_events(req: Request) -> Reply:
    """The workspace's Events in ascending `seq`, a page at a time."""
    workspace_wide(req.principal, "the Event Ledger")
    raw_limit = req.query.get("limit", "50")
    try:
        limit = int(raw_limit)
    except ValueError:
        raise store.bad_request(f"limit must be an integer, not {raw_limit!r}") from None
    if not 1 <= limit <= 500:
        raise store.bad_request("limit must be between 1 and 500")
    after = 0
    if "after_seq" in req.query:
        after = _position(req.query["after_seq"], "after_seq")
    if "cursor" in req.query:
        after = max(after, _after_cursor(req.query["cursor"]))
    where, args = _filters(req)
    rows = req.conn.execute(
        "SELECT e.seq, e.doc FROM sortyard.event AS e"
        f" WHERE e.workspace_id = %s AND e.seq > %s AND {where}"
        " ORDER BY e.seq LIMIT %s",
        [req.workspace_id, after, *args, limit + 1],
    ).fetchall()
    items = [dict(doc) for _, doc in rows[:limit]]
    more = len(rows) > limit
    return Reply(
        200, {"items": items, "next_cursor": _cursor(rows[limit - 1][0]) if more else None}
    )


@dataclass
class EventStream:
    """What `streamEvents` answers: the stream the API service then writes."""

    workspace_id: str
    #: The position the stream starts after.
    after: int
    #: The SQL condition and its arguments the filters keep.
    where: str
    args: list[Any]


@handles("streamEvents")
def stream_events(req: Request) -> Reply:
    """Checks the request and fixes the stream's start; the service writes the stream."""
    workspace_wide(req.principal, "the Event Ledger")
    last_id = next((v for k, v in req.headers.items() if k.lower() == "last-event-id"), None)
    if last_id is not None and last_id.strip():
        after = _position(last_id.strip(), "Last-Event-ID")
    elif "after_seq" in req.query:
        after = _position(req.query["after_seq"], "after_seq")
    else:
        row = req.conn.execute("SELECT COALESCE(max(seq), 0) FROM sortyard.event").fetchone()
        after = int(row[0]) if row else 0
    where, args = _filters(req)
    return Reply(200, EventStream(req.workspace_id, after, where, args))


@dataclass
class Follower:
    """Follows the ledger from a position, one read at a time (see the module's docstring)."""

    stream: EventStream
    clock: Callable[[], float] = time.monotonic
    #: Gaps not yet stepped past: their first position, when first seen and the transactions
    #: then in progress.
    gaps: dict[int, tuple[float, frozenset[str]]] = field(default_factory=dict)

    def read(self, conn: Conn) -> tuple[list[tuple[int, Doc]], bool]:
        """The next Events of the stream, in `seq` order, and whether more may be read now.
        `conn` is in autocommit: every statement is its own transaction."""
        s = self.stream
        rows = conn.execute(
            "SELECT e.seq, CASE WHEN e.workspace_id = %s AND "
            f"{s.where} THEN e.doc END FROM sortyard.event AS e"
            " WHERE e.seq > %s ORDER BY e.seq LIMIT %s",
            [s.workspace_id, *s.args, s.after, BATCH],
        ).fetchall()
        if not rows:
            self.gaps.clear()
            return [], False
        # Taken after the rows were read: every transaction that could still hold a position
        # the read did not see is in this set.
        found = conn.execute(
            "SELECT ARRAY(SELECT x::text FROM pg_snapshot_xip(pg_current_snapshot()) AS x)"
        ).fetchone()
        running = frozenset(found[0] if found else ())
        now = self.clock()
        out: list[tuple[int, Doc]] = []
        for seq, doc in rows:
            start = s.after + 1
            if seq > start:
                seen, then = self.gaps.setdefault(start, (now, running))
                settled = now - seen >= GAP_SETTLE_SECONDS and not (then & running)
                if not settled and now - seen < GAP_LIMIT_SECONDS:
                    return out, False
                del self.gaps[start]
            if doc is not None:
                out.append((int(seq), dict(doc)))
            s.after = int(seq)
        return out, len(rows) == BATCH
