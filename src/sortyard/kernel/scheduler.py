"""The scheduler: the owner of `admitted`, the queue (HARNESS-V3 section 3.1).

An item is dispatched when every item it is blocked by is merged and its lane has a free slot.
A blocker is merged when it is in a merged state of its own pinned table (SY-DEC-040), else, for
an item admitted before items pinned their tables, of the image's.
Among a lane's queued items whose blockers are merged, one whose spec (as amended) lists it
"now", an urgent fix, goes before every one whose spec does not (sy-scheduler-urgent-first).
Within each of the two, the one most others wait on goes first (SY-DEC-040's I117 amendment,
P4, `held-first`): its held count is the number of items not ended that wait on it, through
blocked_by links, transitively (`sortyard.kernel.asks.HELD`).
Between equal counts the one admitted first goes first; that is link order, since an item
cannot be dispatched before what it is blocked by. Only the first of them is dispatched: one
that asks while others rank before it is not, whatever slots are free, and is dispatched when
it asks again with nothing ready ranked before it. Nothing is granted ahead of its ask: an item
holding a grant is dispatched whenever it asks, so a grant taken ahead of another ranked
before it would be dispatched first. The scheduler is outside
the item workflow, so the order changes nothing a running workflow replays.

Admission order is `position`, which admission writes with the item, not the order the items'
workflows record `admitted`: those run apart and record in any order, so an item whose record
is still to come keeps its place (for FIRST_RECORD_WINDOW), and a later one waits for it.
`position` is taken at insert, not commit: an item whose admission has not committed is not
seen, and is not admitted yet. For admissions whose transactions overlap, `position` may
differ from the order they were answered in; it is the rule, since both were asked for at the
same moment (SORTYARD-190).

A lane's slot count is `slots` in its capability file. A slot is held from the grant until the
item ends (merged or withdrawn), a wait on a need and a decision included, or until it enters a
state whose table gives the slot back (`slot = "release"`); one whose table says
`slot = { release-after = "<duration>" }` keeps the grant until that window ends, then gives it
back here, before the next grant (sy-escalated-slot-grace); only a merge clears
a link, so what a withdrawn item blocks stays queued, and asks a person to relink or withdraw it
(`sortyard.kernel.asks`, cause `blocker-withdrawn`).
So a lane never has more than `slots` items out of the queue: a need that fails for the whole
lane parks at most that many and the rest stay queued, and no build starts beside them. The
cost is that an item waiting on a need of its own keeps one slot until its wait ends.

The grant is a row (`sortyard.item_slot`), written under a lock on the lane, so answers given
at the same moment by any number of workers cannot both take the last slot, and an answer
given twice is one grant. The scheduler holds nothing in memory. An item it cannot dispatch
yet gets no reply; whoever observes open stays asks again (`sortyard.kernel.observer`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

from sortyard.kernel.asks import HELD
from sortyard.kernel.capabilities import Lane
from sortyard.kernel.item import STEP_TIMEOUT, Payload
from sortyard.kernel.states import StateTable, merged_states
from sortyard.kernel.store import Conn, Connect, inputs_ready, latest_input, pins_ready

SCHEDULER_OWNER = "scheduler"
DISPATCHED: Payload = {"outcome": "dispatched", "detail": {}}

# How long an admitted item with no state yet keeps its place: its workflow, started in
# admission's transaction, first records `admitted`, a step bounded by STEP_TIMEOUT a try;
# two tries cover one that timed out. Past that the item is taken as stuck (no workflow, or a
# dead one), so it cannot hold its lane: it no longer counts until it records.
FIRST_RECORD_WINDOW = 2 * STEP_TIMEOUT


# The lane's queued items that hold no grant and whose blockers are all merged, the one most
# others wait on first, then oldest first; an admitted item that has not recorded its first
# state within the window counts as queued.
# An item of a workspace an operator drain is in force in (sy-operator-drain) is not ready: no
# slot is granted to it, so it does not head the ranking ahead of another workspace's item that
# could take the slot. Its row and position are untouched: after resume it ranks as it did.
# An item whose spec of now (its latest amended input version, else what it was admitted with)
# says list "now" (an urgent fix: a security or red-main fix) ranks before every one that does
# not (sy-scheduler-urgent-first); within each group the order is held-first, then position.
def _ready(pinned: bool, drains: bool = False, inputs: bool = False) -> str:
    merged = "COALESCE(bs.merged_states, %(merged)s)" if pinned else "%(merged)s"
    undrained = (
        "   AND NOT EXISTS (SELECT 1 FROM sortyard.drain AS d"
        "                   WHERE d.workspace_id = i.workspace_id)"
        if drains
        else ""
    )
    return (
        "SELECT i.workspace_id, i.id, i.state_kind, i.position FROM sortyard.item AS i"
        " JOIN sortyard.item_spec AS s"
        "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
        f"{latest_input('s', inputs)}"
        " WHERE s.lane = %(lane)s AND (i.state_kind = 'queue'"
        "        OR i.state IS NULL AND i.created_at > %(at)s::timestamptz - %(window)s)"
        "   AND NOT EXISTS (SELECT 1 FROM sortyard.item_slot AS g"
        "                   WHERE (g.workspace_id, g.item_id) = (i.workspace_id, i.id)"
        "                     AND (g.release_at IS NULL OR g.release_at > %(at)s::timestamptz))"
        "   AND NOT EXISTS (SELECT 1 FROM sortyard.item_link AS l JOIN sortyard.item AS b"
        "                     ON (b.workspace_id, b.id) = (l.workspace_id, l.blocked_by)"
        "                   LEFT JOIN sortyard.item_spec AS bs"
        "                     ON (bs.workspace_id, bs.item_id) = (b.workspace_id, b.id)"
        "                   WHERE (l.workspace_id, l.item_id) = (i.workspace_id, i.id)"
        f"                     AND NOT COALESCE(b.state = ANY({merged}), false))"
        f"{undrained}"
        " ORDER BY COALESCE(v.spec, s.spec)->>'list' IS NOT DISTINCT FROM 'now' DESC,"
        f" (SELECT count(*) FROM ({HELD}) AS held) DESC, i.position LIMIT %(free)s"
    )


# Grants whose item has not ended: a merged item and a withdrawn one both free their slot, and
# so does a grant whose window has ended (sy-escalated-slot-grace), before it is deleted.
_HELD = (
    "SELECT count(*) FROM sortyard.item_slot AS g JOIN sortyard.item AS i"
    "   ON (i.workspace_id, i.id) = (g.workspace_id, g.item_id)"
    " WHERE g.lane = %(lane)s AND i.state_kind IS DISTINCT FROM 'terminal'"
    "   AND (g.release_at IS NULL OR g.release_at > %(at)s::timestamptz)"
)

# The lane's grants kept through a short wait whose window has ended (sy-escalated-slot-grace):
# given back exactly as a release state gives its grant back on entry.
_DUE = "DELETE FROM sortyard.item_slot WHERE lane = %(lane)s AND release_at <= %(at)s::timestamptz"

# Every window and expiry a pass reads (the cleanup above, the held count, the ranking's queued
# items) is read against one time, `at`: the clock read once, after the lane's lock is taken
# (`cutoff`). Not now(): that is when the transaction began, before it waited for the lock, so
# a window that ended during the wait would still count as held. Not the clock read per
# statement either: a grant an uncommitted in-time answer is pausing would be left by the
# cleanup (its window not yet ended) and then counted free by the held count (ended by then),
# and the lane overbooked once the answer commits. Read against one time, a window the cleanup
# leaves is one the held count counts, and one ended by then makes the cleanup wait for the
# answer's row and see its pause.
CUTOFF = "SELECT clock_timestamp()"


def cutoff(conn: Conn) -> datetime:
    """The one time a pass reads every window and expiry against (see CUTOFF): taken once the
    lane's lock is held, or, for a read (the pickup preview), the time it says it computed at."""
    row = conn.execute(CUTOFF).fetchone()
    assert row is not None
    when: datetime = row[0]
    return when


def free_slots(conn: Conn, lane: Lane, at: datetime) -> int:
    """How many of the lane's slots no item that has not ended holds, at `at` (`cutoff`)."""
    held = conn.execute(_HELD, {"lane": lane.name, "at": at}).fetchone()
    assert held is not None
    return max(0, lane.slots - int(held[0]))


Key = tuple[str, str]  # (workspace, item)


def ranking(
    conn: Conn, lane: Lane, merged: list[str], at: datetime
) -> list[tuple[str, str, str | None, int]]:
    """The scheduler's order, as a read: the lane's ready items (workspace, item, state kind,
    admission position) that its free slots take, in the order they are granted (list "now"
    first, then held-first, then admission order). A ready item past the free slots is not in
    it. It writes nothing; the scheduler grants the first of it to an item that asks, under the
    lane's lock, and the pickup preview (getPickupPreview) shows it. Every expiry is read at
    `at` (`cutoff`)."""
    values = {
        "at": at,
        "lane": lane.name,
        "merged": merged,
        "window": FIRST_RECORD_WINDOW,
        "free": free_slots(conn, lane, at),
    }
    drains = conn.execute("SELECT to_regclass('sortyard.drain') IS NOT NULL").fetchone()
    query = _ready(pins_ready(conn), bool(drains and drains[0]), inputs_ready(conn))
    rows = conn.execute(query, values)
    return [(row[0], row[1], row[2], int(row[3])) for row in rows]


def takes(ranked: Sequence[Key], key: Key) -> bool:
    """Whether the scheduler grants `key` a slot when it asks, its lane ranked `ranked`: only
    the first of the ranking is granted (held-first holds whichever asks first)."""
    return bool(ranked) and (ranked[0][0], ranked[0][1]) == key


def grant_order(ranked: Mapping[str, Sequence[Key]], asks: Sequence[Key]) -> list[Key]:
    """The order in which passes of the observer get slots granted, as a read: each pass asks
    for every item in `asks` order (the observer's: admission position, every lane together),
    and the scheduler grants one that it `takes` from its lane's ranking. A grant takes the
    item out of its lane's ranking and one of the lane's free slots, which the ranking was cut
    to, and changes no held count, so the rest keep their order. Passes go on until one grants
    nothing. It writes nothing; the pickup preview (getPickupPreview) shows it."""
    left = {lane: [(key[0], key[1]) for key in keys] for lane, keys in ranked.items()}
    lane_of = {key: lane for lane, keys in left.items() for key in keys}
    order: list[Key] = []
    granted = True
    while granted:
        granted = False
        for asker in asks:
            key = (asker[0], asker[1])
            lane = lane_of.get(key)
            if lane is not None and takes(left[lane], key):
                order.append(left[lane].pop(0))
                granted = True
    return order


def grant(conn: Conn, tenant: str, item: str, lane: str) -> None:
    conn.execute(
        "INSERT INTO sortyard.item_slot (workspace_id, item_id, lane) VALUES (%s, %s, %s)"
        " ON CONFLICT DO NOTHING",
        (tenant, item, lane),
    )


def release_due(conn: Conn, lane: str, at: datetime) -> None:
    """Give back the lane's grants whose window has ended (`slot = { release-after }`,
    sy-escalated-slot-grace). Its window is a time in the grant's row (`release_at`), so it
    ends when it says whether or not the kernel restarted meanwhile; a stay left before it
    clears it. Run under the lane's lock, before anything is granted, at the pass's `cutoff`."""
    conn.execute(_DUE, {"lane": lane, "at": at})


class Scheduler:
    def __init__(
        self, connect: Connect, lanes: Mapping[str, Lane], table: StateTable | None = None
    ) -> None:
        self._connect, self._lanes, self._merged = connect, lanes, merged_states(table)

    def sweep(self) -> None:
        """Give back every grant of this service's lanes whose window has ended (`slot = {
        release-after }`, sy-escalated-slot-grace), whether or not anything asks for a slot:
        the kernel runs it once an observer pass. Each lane under its lock, as a grant is
        made; the queued items it frees are dispatched when they next ask."""
        for name in sorted(self._lanes):
            with self._connect() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"lane:{name}",))
                release_due(conn, name, cutoff(conn))

    def __call__(self, call: Payload) -> Payload | None:
        """`dispatched` when the item holds a slot or is given one now; else nothing."""
        tenant, item = str(call["tenant"]), str(call["item"])
        with self._connect() as conn:
            row = conn.execute(
                "SELECT lane FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
                (tenant, item),
            ).fetchone()
            if row is None or row[0] not in self._lanes:
                return None  # not admitted with a spec, or on a lane this service does not run
            lane = self._lanes[row[0]]
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"lane:{lane.name}",))
            at = cutoff(conn)  # after the lock: one time for the whole pass
            release_due(conn, lane.name, at)
            granted = conn.execute(
                "SELECT 1 FROM sortyard.item_slot WHERE workspace_id = %s AND item_id = %s",
                (tenant, item),
            ).fetchone()
            if granted is not None:
                return DISPATCHED
            ranked = ranking(conn, lane, self._merged, at)
            keys = [(row[0], row[1]) for row in ranked]
            # Held-first holds whichever asks first: an item ranked after another ready one is
            # not dispatched, however many slots are free, and nothing is granted ahead of its
            # ask (a grant is a dispatch: one taken ahead would be dispatched out of order).
            if not takes(keys, (tenant, item)):
                return None
            grant(conn, tenant, item, lane.name)
        return DISPATCHED
