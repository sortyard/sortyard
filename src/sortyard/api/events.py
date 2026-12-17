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

Every Event is served as an item read serves its timeline (`handlers._served`, audit S1): what
a check printed or a reviewer wrote (an escalation's copy of the stay's detail, a question's
detail) is withheld, never read through the ledger (R7), and credential-shaped text is masked.
A personal credential's id (SY-DEC-028 (3)) is its owner's alone: every one in an Event (a
credential's add, remove or use, wherever it stands) is withheld unless the registry
(`sortyard.model_credential`) records the caller's full principal id as its owner (`owned`).

Ledger positions come from an identity column: they are not gapless (an aborted or
conflicting append consumes one) and a lower seq can commit after a higher one. The follower
therefore never steps past a position it has not seen until the position is accounted for:
when the gap was first seen, every transaction then in progress (each virtual transaction in
`pg_locks`, read after the snapshot that showed the gap) is noted, and the gap is stepped past
only on a read whose snapshot is taken after all of them have ended, so the Event, if it ever
commits, is in that read. A client that resumes from the last id it received thus misses
nothing and is sent nothing twice. A stream opened at the ledger's end notes the same, with the
snapshot it opened at: an Event below that end that commits afterwards is sent first, once
every transaction that could hold one has ended. This holds only where no transaction can be
prepared (a prepared one holds no virtual transaction lock): a stream is refused (503) on a
Postgres whose `max_prepared_transactions` is not 0.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sortyard.api import store
from sortyard.api.handlers import Reply, Request, _served, handles, workspace_wide
from sortyard.api.store import Conn, Doc
from sortyard.secrets import slots

EVENT_STREAM = "text/event-stream"
#: Seconds between two keep-alive comments on an idle stream.
KEEPALIVE_SECONDS = 15.0
#: Seconds between two reads of the ledger while a stream follows it.
POLL_SECONDS = 0.25
#: Seconds between two checks that the stream's caller may still read the ledger.
RECHECK_SECONDS = 1.0
#: Seconds a stream's frame may take to write at most (and never past its token's expiry): a
#: reader that takes longer ends its stream.
WRITE_SECONDS = 10.0
#: A frame is written in chunks of at most this many bytes, each with a deadline of at most
#: `CHUNK_SECONDS`; the caller's authorization is read again before every chunk, so a reader
#: that stalls a frame is never sent more of it once its authorization is lost.
CHUNK_BYTES = 4096
CHUNK_SECONDS = 1.0
#: Rows read per look at the ledger.
BATCH = 500

#: The filters the spec declares on both operations, by query parameter: the SQL each keeps.
_FILTERS = {
    "object_kind": "e.object_kind = %s",
    "object_id": "e.object_id = %s",
    "actor_id": "e.doc -> 'actor' ->> 'id' = %s",
    "transition": "e.transition = %s",
}


#: A ledger position as the spec declares one (`after_seq`, `Last-Event-ID`, a cursor's): 1 to
#: 19 ASCII digits (the spec's pattern), leading zeros allowed (`0012` is 12); anything else
#: is refused 400.
DIGITS = re.compile(r"[0-9]{1,19}")


def _position(raw: str, name: str) -> int:
    if DIGITS.fullmatch(raw) is None:
        raise store.bad_request(f"{name} must be 1 to 19 ASCII digits, not {raw!r}")
    return int(raw)


def _filters(req: Request, own: Owned) -> tuple[str, list[Any]]:
    """The SQL the declared filters keep. A filter value that names a personal credential the
    caller does not own (`own`, see `owned`) keeps nothing, as an unknown id does: an Event
    that would match it is served with that id withheld, so it is never a match, and whether
    the ledger holds such an id is not told by what a filter returns."""
    clauses, args = [], []
    for name, clause in _FILTERS.items():
        value = req.query.get(name)
        if value is not None:
            if _withheld(value, own, WITHHELD_ID) != value:
                return "FALSE", []
            clauses.append(clause)
            args.append(value)
    return " AND ".join(clauses) or "TRUE", args


#: A personal credential's id in a text, as `slots.withhold_personal` finds one
#: (`slots._PERSONAL_IN_TEXT`): `<source>/<provider>/p-<8 hex>-<name>`, or its store name
#: alone, quoted or not.
_PERSONAL = slots._PERSONAL_IN_TEXT


@dataclass(frozen=True)
class Owned:
    """The personal credential ids a caller owns, as the registry (`sortyard.model_credential`)
    records them: the ids whose recorded owner is the caller's full principal id, in its
    workspace (`ids`), and the store names (an id's last part, as a text may name one alone)
    that no credential of anyone else carries (`names`). Ownership is never read from an id's
    shape (its 8-hex owner field is a hash prefix two principals can share): an id the registry
    does not record as the caller's, a removed one included, is withheld."""

    ids: frozenset[str] = frozenset()
    names: frozenset[str] = frozenset()

    def __contains__(self, found: object) -> bool:
        return found in self.ids or found in self.names


#: The registry's personal credentials that are the caller's (%s: principal id, workspace) or
#: carry a store name one of the caller's carries.
_OWNED = (
    "SELECT c.id, c.owner_id = %s AND c.workspace_id = %s FROM sortyard.model_credential AS c"
    " WHERE c.scope = 'personal' AND substring(c.id from '[^/]*$') IN ("
    "  SELECT substring(m.id from '[^/]*$') FROM sortyard.model_credential AS m"
    "  WHERE m.scope = 'personal' AND m.owner_id = %s AND m.workspace_id = %s)"
)


def owned(conn: Conn, workspace_id: str, actor: Doc) -> Owned:
    """The personal credentials `actor` owns in `workspace_id`, read from the registry now
    (none when it is no operator: only a person owns one)."""
    principal = actor.get("id") if actor.get("kind") == "operator" else None
    if not isinstance(principal, str) or not principal:
        return Owned()
    rows = conn.execute(_OWNED, [principal, workspace_id, principal, workspace_id]).fetchall()
    mine = {str(r[0]) for r in rows if r[1]}
    foreign = {str(r[0]).rpartition("/")[2] for r in rows if not r[1]}
    return Owned(
        frozenset(mine), frozenset(i.rpartition("/")[2] for i in mine) - frozenset(foreign)
    )


#: A withheld personal credential's id where the Event's envelope (its object's id) must stay
#: a common id (event.schema.json).
WITHHELD_ID = "withheld-personal-credential"


def _withheld(value: Any, own: Owned, instead: str) -> Any:
    """`value` with every personal credential's id in it replaced by `instead`, at any depth,
    but the caller's own (`own`: exactly the ids the registry records as the caller's)."""
    if isinstance(value, dict):
        return {key: _withheld(inner, own, instead) for key, inner in value.items()}
    if isinstance(value, list):
        return [_withheld(inner, own, instead) for inner in value]
    if isinstance(value, str):
        return _PERSONAL.sub(
            lambda m: m.group(0) if m.group(0).strip("'") in own else instead, value
        )
    return value


def shown_as(own: Owned) -> Callable[[Doc], Doc]:
    """How an Event is served to `actor`. Its facts are served as the item's timeline serves
    them (`_served`: what a check printed or a reviewer wrote withheld, R7; credential-shaped
    text masked); its envelope (ids, parties, object, transition, refs, seq) is the ledger's
    own, which holds ids only, so it stays valid against event.schema.json. Every personal
    credential's id in either is withheld but the actor's own (`own`, see `owned`)."""

    def shown(doc: Doc) -> Doc:
        stored = dict(doc)
        envelope = {key: value for key, value in stored.items() if key != "facts"}
        out: Doc = _withheld(envelope, own, WITHHELD_ID)
        if "facts" in stored:
            facts = _served(stored).get("facts")
            out["facts"] = _withheld(facts, own, "a personal credential")
        return out

    return shown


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
    own = owned(req.conn, req.workspace_id, req.actor)
    where, args = _filters(req, own)
    rows = req.conn.execute(
        "SELECT e.seq, e.doc FROM sortyard.event AS e"
        f" WHERE e.workspace_id = %s AND e.seq > %s AND {where}"
        " ORDER BY e.seq LIMIT %s",
        [req.workspace_id, after, *args, limit + 1],
    ).fetchall()
    shown = shown_as(own)
    items = [shown(doc) for _, doc in rows[:limit]]
    more = len(rows) > limit
    return Reply(
        200, {"items": items, "next_cursor": _cursor(rows[limit - 1][0]) if more else None}
    )


#: The transactions in progress anywhere in the cluster, by virtual transaction id: every one
#: holds the lock on its own (`pg_locks` shows them whoever's they are).
_RUNNING = (
    "SELECT COALESCE(array_agg(virtualxid), '{}') FROM pg_locks"
    " WHERE locktype = 'virtualxid' AND granted"
)


def running(conn: Conn) -> frozenset[str]:
    """The virtual transaction ids in progress now."""
    found = conn.execute(_RUNNING).fetchone()
    return frozenset(found[0] if found else ())


@dataclass(frozen=True)
class Late:
    """What a stream opened at the ledger's end knows of the snapshot it opened at: the end
    (`upto`), the snapshot's oldest transaction still in progress (`xmin`, as the 32-bit id
    rows carry), and the positions at or below the end it showed of transactions no older than
    that (`seen`). An Event at or below the end written by such a transaction and not among them
    committed after the stream opened, by one of the `waiting` transactions (in progress just
    after the snapshot), and is sent once they have all ended."""

    upto: int
    xmin: int
    seen: frozenset[int]
    waiting: frozenset[str]


#: A row's 32-bit `xmin` is no older than %s (a 32-bit xid), modulo wraparound; a frozen row's
#: (below 3) never is.
_NO_OLDER = (
    "(e.xmin::text::bigint >= 3"
    " AND (e.xmin::text::bigint - {xmin} + 4294967296) % 4294967296 < 2147483648)"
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
    #: The caller: which personal credentials it owns is read from the registry again at
    #: every read of the ledger (`owned`), and each Event served as `shown_as` serves it.
    actor: Doc = field(default_factory=dict)
    #: For a stream opened at the ledger's end: the Events below it still to come.
    late: Late | None = None
    #: Whether the caller may still read the ledger (set by sortyard.api.routing: the token
    #: and its role, workspace and scope are checked again as the request's were): when its
    #: token expires (`time.time()` seconds), which no write of the stream may outlast, or None
    #: when it may no longer read.
    authorized: Callable[[Conn], float | None] | None = None


#: The setting `prepared_transactions_off` reads.
PREPARED_SETTING = "SELECT current_setting('max_prepared_transactions')"


def prepared_transactions_off(conn: Conn) -> None:
    """Refuses (503 prepared_transactions) to serve a stream on a Postgres that allows
    prepared transactions. A prepared transaction holds no virtual transaction lock, so
    `running` cannot see it: a stream could step past a position it holds and never send the
    Event if it commits. Sortyard's Postgres runs with `max_prepared_transactions = 0` (the
    default), where no transaction can be prepared."""
    found = conn.execute(PREPARED_SETTING).fetchone()
    if found is None or str(found[0]).strip() != "0":
        raise store.ApiError(
            503,
            "Service Unavailable",
            "the event stream needs Postgres with max_prepared_transactions = 0 (it is"
            f" {found[0] if found else 'unknown'}): a prepared transaction could commit an"
            " Event the stream has already stepped past",
            "prepared_transactions",
        )


@handles("streamEvents")
def stream_events(req: Request) -> Reply:
    """Checks the request and fixes the stream's start; the service writes the stream."""
    workspace_wide(req.principal, "the Event Ledger")
    prepared_transactions_off(req.conn)
    last_id = next((v for k, v in req.headers.items() if k.lower() == "last-event-id"), None)
    late = None
    if last_id is not None and last_id.strip():
        after = _position(last_id.strip(), "Last-Event-ID")
    elif "after_seq" in req.query:
        after = _position(req.query["after_seq"], "after_seq")
    else:
        # The end and the snapshot it is read in, in one statement; what is in progress is read
        # after it, so every transaction that could still commit an Event below it is noted.
        xmin = "(pg_snapshot_xmin(s)::text::bigint %% 4294967296)"
        row = req.conn.execute(
            "SELECT (SELECT COALESCE(max(seq), 0) FROM sortyard.event), "
            + xmin
            + ", ARRAY(SELECT e.seq FROM sortyard.event AS e WHERE e.workspace_id = %s AND "
            + _NO_OLDER.replace("%", "%%").format(xmin=xmin)
            + ") FROM pg_current_snapshot() AS s",
            [req.workspace_id],
        ).fetchone()
        assert row is not None
        after = int(row[0])
        late = Late(after, int(row[1]), frozenset(row[2]), running(req.conn))
    where, args = _filters(req, owned(req.conn, req.workspace_id, req.actor))
    return Reply(200, EventStream(req.workspace_id, after, where, args, dict(req.actor), late))


@dataclass
class Follower:
    """Follows the ledger from a position, one read at a time (see the module's docstring)."""

    stream: EventStream
    #: The gap the stream waits at: its first position and the transactions in progress just
    #: after the snapshot that first showed it.
    gap: tuple[int, frozenset[str]] | None = None
    late: Late | None = field(default=None)

    def __post_init__(self) -> None:
        self.late = self.stream.late

    def read(self, conn: Conn) -> tuple[list[tuple[int, Doc]], bool]:
        """The next Events of the stream, in `seq` order, and whether more may be read now.
        `conn` is in autocommit: every statement is its own transaction."""
        s = self.stream
        shown = shown_as(owned(conn, s.workspace_id, s.actor))
        # In progress before this read's snapshot: a noted transaction absent here has ended,
        # so what it committed is in the read.
        before = running(conn)
        out: list[tuple[int, Doc]] = []
        if self.late is not None:
            if self.late.waiting & before:
                return [], False
            # Below the end the stream opened at, what its snapshot did not see: sent first, in
            # seq order, before anything above the end.
            late, self.late = self.late, None
            rows = conn.execute(
                "SELECT e.seq, e.doc FROM sortyard.event AS e"
                f" WHERE e.workspace_id = %s AND {s.where} AND e.seq <= %s AND "
                + _NO_OLDER.replace("%", "%%").format(xmin="%s")
                + " ORDER BY e.seq",
                [s.workspace_id, *s.args, late.upto, late.xmin],
            ).fetchall()
            out.extend((int(seq), shown(doc)) for seq, doc in rows if seq not in late.seen)
        rows = conn.execute(
            "SELECT e.seq, CASE WHEN e.workspace_id = %s AND "
            f"{s.where} THEN e.doc END FROM sortyard.event AS e"
            " WHERE e.seq > %s ORDER BY e.seq LIMIT %s",
            [s.workspace_id, *s.args, s.after, BATCH],
        ).fetchall()
        if not rows:
            self.gap = None
            return out, False
        for seq, doc in rows:
            start = s.after + 1
            if seq > start:
                if self.gap is None or self.gap[0] != start:
                    # First seen: what is in progress now (after this read's snapshot) holds
                    # every position below `seq` the snapshot did not show.
                    self.gap = (start, running(conn))
                    return out, False
                if self.gap[1] & before:
                    return out, False
                # Every transaction that could hold it ended before this read: never coming.
                self.gap = None
            if doc is not None:
                out.append((int(seq), shown(doc)))
            s.after = int(seq)
        return out, len(rows) == BATCH
