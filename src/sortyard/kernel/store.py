"""What the lane runtime keeps in Postgres (migration 0004; HARNESS-V3 sections 3.1, 3.3).

Nothing here is held in a process: a kernel service that restarts reads all of it back.

- `Items` reads an admitted item's spec (`ItemSpec`: lane, repository, base branch, needs, the
  spec itself) and the **open stays**: every item that is in a state an owner can move it out
  of, with the dispatch number, action, detail and deadline its workflow recorded on entering.
  That one query is all an observer knows. It is also the preflight's result sink
  (`record_probe`).
- `PgGapRegistry` is `sortyard.kernel.preflight.GapRegistry` on two tables. The rule that a
  need of a lane has at most one open gap item is a unique index, so it holds across
  processes; opening or finding the gap item and linking the work item are one transaction.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import astuple, dataclass, field
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard.kernel import scope as scopes
from sortyard.kernel import trace_ids
from sortyard.kernel.policy import CLOSING, FIX_DIFF_RULE
from sortyard.kernel.preflight import GapItem, ProbeRecord
from sortyard.kernel.states import COMMAND, COMMAND_STATE
from sortyard.kernel.states import command as is_command

Conn = psycopg.Connection[Any]
Connect = Callable[[], Conn]
# The kinds of state an owner moves an item out of (a decision is a pass, not a stay).
OPEN_KINDS = ("queue", "work", "need")

_PINS_READY = False

# An open stay, oldest item first (admission position, every workspace together): the stays
# one pass of the observer reads and asks each stay's owner about, in this order.
_OPEN_STAY_FROM = (
    " FROM sortyard.item AS i JOIN sortyard.item_run AS r"
    "   ON (r.workspace_id, r.item_id, r.sequence) = (i.workspace_id, i.id, i.sequence)"
    " WHERE i.state_kind = ANY(%s) AND r.dispatch IS NOT NULL"
)
_OPEN_STAYS = (
    "SELECT i.workspace_id AS tenant, i.id AS item, i.state, i.owner, r.dispatch,"
    "       r.attempt, r.action, r.detail, r.cause, i.entered_at, r.deadline"
    + _OPEN_STAY_FROM
    + " ORDER BY i.position"
)
# The same stays, of one owner, as keys alone (workspace, item): nothing a stay's run carries
# (its detail holds reviewer-written text) is read.
_OPEN_STAY_KEYS = (
    "SELECT i.workspace_id, i.id" + _OPEN_STAY_FROM + " AND i.owner = %s ORDER BY i.position"
)


def open_stay_keys(conn: Conn, owner: str) -> list[tuple[str, str]]:
    """The (workspace, item) of every open stay `owner` owns, in the order the observer asks
    about them (`Items.open_stays`), as a read inside the caller's transaction: the pickup
    preview reads the scheduler's asks from its own snapshot. It reads ids only."""
    rows = conn.execute(_OPEN_STAY_KEYS, (list(OPEN_KINDS), owner)).fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


def pins_ready(conn: Conn) -> bool:
    """Whether the database holds what items pin (migration 0021: `sortyard.item_pin` and
    item_spec's `definitions`, `merged_states` and `decision_policy`, made in one transaction).

    The chart runs migrations before an upgrade's new pods (a pre-upgrade hook); a database that
    has not run them yet (an install that ran them after its pods, as the chart once did) is still
    read and written as the release before did. Once seen, it is kept: a migration is never
    undone."""
    global _PINS_READY
    if not _PINS_READY:
        row = conn.execute("SELECT to_regclass('sortyard.item_pin') IS NOT NULL").fetchone()
        _PINS_READY = bool(row and row[0])
    return _PINS_READY


_PIN_REQUESTS_READY = False


def pin_requests_ready(conn: Conn) -> bool:
    """Whether an item's pin records the request and workflow markers it was kept for, and may
    be corrected once to a legacy start the engine kept (migration 0054); once seen, kept."""
    global _PIN_REQUESTS_READY
    if not _PIN_REQUESTS_READY:
        row = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema ="
            " 'sortyard' AND table_name = 'item_pin' AND column_name = 'legacy_start')"
        ).fetchone()
        _PIN_REQUESTS_READY = bool(row and row[0])
    return _PIN_REQUESTS_READY


_INPUTS_READY = False
_DURATIONS_READY = False
_SCOPE_READY = False

#: How many of a check's latest runs, and of how many days back, its checking limit is from; and
#: the base branch's latest heads whose checks are the ones that count.
RUNS_KEPT, RUNS_DAYS, HEADS_KEPT = 10, 30, 3


def durations_ready(conn: Conn) -> bool:
    """Whether the database keeps check run durations (migration 0024); once seen, kept."""
    global _DURATIONS_READY
    if not _DURATIONS_READY:
        row = conn.execute(
            "SELECT to_regclass('sortyard.check_run_duration') IS NOT NULL"
        ).fetchone()
        _DURATIONS_READY = bool(row and row[0])
    return _DURATIONS_READY


def record_durations(
    conn: Conn, repository: str, base: str, head: str, runs: Sequence[tuple[int, str, float, str]]
) -> None:
    """Keep what completed check runs (id, name, seconds, when it finished) of `repository`'s
    `head` on `base` took, each run once."""
    if not durations_ready(conn):
        return
    for run_id, name, seconds, finished in runs:
        if run_id <= 0 or not finished:  # a run not known by id and end cannot be kept once
            continue
        conn.execute(
            "INSERT INTO sortyard.check_run_duration"
            " (repository, run_id, base, head, name, seconds, finished_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (repository, run_id, base, head, name, seconds, finished),
        )


def longest_check(
    conn: Conn, repository: str, base: str, names: Collection[str] | None = None
) -> float | None:
    """The longest any check of `repository`'s `base` took in its latest `RUNS_KEPT` runs (by
    when they finished) of the last `RUNS_DAYS` days, in seconds. Only the checks the base's
    latest `HEADS_KEPT` heads ran count (a check no longer wanted drops out), and of those only
    `names` when given (the lane's configured checks). None when none is kept (or before 0024)."""
    if not durations_ready(conn):
        return None
    row = conn.execute(
        "WITH kept AS (SELECT * FROM sortyard.check_run_duration"
        "   WHERE repository = %s AND base = %s"
        "     AND finished_at > now() - make_interval(days => %s)),"
        " heads AS (SELECT head FROM kept GROUP BY head ORDER BY max(finished_at) DESC LIMIT %s),"
        " ranked AS (SELECT seconds, row_number() OVER"
        "   (PARTITION BY name ORDER BY finished_at DESC, run_id DESC) AS n FROM kept"
        "   WHERE name IN (SELECT name FROM kept WHERE head IN (SELECT head FROM heads))"
        "     AND (%s::text[] IS NULL OR name = ANY(%s::text[])))"
        " SELECT max(seconds) FROM ranked WHERE n <= %s",
        (repository, base, RUNS_DAYS, HEADS_KEPT, wanted := _names(names), wanted, RUNS_KEPT),
    ).fetchone()
    return None if row is None or row[0] is None else float(row[0])


def _names(names: Collection[str] | None) -> list[str] | None:
    return None if names is None else sorted(names)


def scope_ready(conn: Conn) -> bool:
    """Whether admission records an item's scope (migration 0025, item_spec's `scope`); once
    seen, kept."""
    global _SCOPE_READY
    if not _SCOPE_READY:
        row = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema ="
            " 'sortyard' AND table_name = 'item_spec' AND column_name = 'scope')"
        ).fetchone()
        _SCOPE_READY = bool(row and row[0])
    return _SCOPE_READY


def scope_of(alias: str, ready: bool) -> str:
    """The SQL of an item's scope of now, `alias` its item_spec and `v` its latest input
    version (`latest_input`): that version's (null: cleared), else what it was admitted with.
    Null means its own repository (sortyard.scope.of)."""
    admitted = f"{alias}.scope" if ready else "NULL::jsonb"
    return f"CASE WHEN v.version IS NULL THEN {admitted} ELSE v.scope END"


def inputs_ready(conn: Conn) -> bool:
    """Whether the database holds amended input versions (migration 0022, `sortyard.item_input`).
    Until then an item's inputs are what it was admitted with, as in the release before; once
    seen, it is kept."""
    global _INPUTS_READY
    if not _INPUTS_READY:
        row = conn.execute("SELECT to_regclass('sortyard.item_input') IS NOT NULL").fetchone()
        _INPUTS_READY = bool(row and row[0])
    return _INPUTS_READY


def latest_input(alias: str, ready: bool) -> str:
    """The SQL of a LEFT JOIN, as `v`, of the item's latest amended input version (migration
    0022; `alias` its item_spec), or of no row before that migration."""
    if not ready:
        return (
            " LEFT JOIN (SELECT NULL::jsonb AS spec, NULL::jsonb AS scope,"
            " NULL::integer AS priority, NULL::integer AS version) AS v ON false"
        )
    return (
        " LEFT JOIN LATERAL (SELECT spec, scope, priority, version FROM sortyard.item_input AS n"
        f"   WHERE (n.workspace_id, n.item_id) = ({alias}.workspace_id, {alias}.item_id)"
        "   ORDER BY version DESC LIMIT 1) AS v ON true"
    )


def merged_of(alias: str, ready: bool) -> str:
    """The SQL for an item's merged states, `alias` its item_spec: its pinned table's, else the
    image's (the one parameter it takes)."""
    return f"COALESCE({alias}.merged_states, %s)" if ready else "%s"


@dataclass(frozen=True)
class ItemSpec:
    """What an item runs with: what it was admitted with, its spec the latest amended one."""

    tenant: str
    item: str
    title: str
    lane: str
    repository: str
    base: str
    needs: tuple[str, ...]
    spec: Mapping[str, Any]
    #: The repositories and paths it may change of now (plan item X1), never None.
    scope: Mapping[str, Any] = field(default_factory=dict)
    #: Its admission's sequence number (item.position, given once when it is admitted and
    #: never reused): its branch is named for it (`github.branch_of`). None: not known.
    admission: int | None = None
    #: The branch its own latest push record names (`PUSHED_BRANCH`), which it keeps exactly;
    #: '': that record names none (from before records named one), so its branch is unknown
    #: and never guessed (`github.BranchUnknown`). None: it has pushed nothing, and its branch
    #: is its admission's (`github.branch_of`).
    #: Once it started over (SY-DEC-049) it is its attempt's own (`attempt_branch`), whatever an
    #: earlier attempt pushed; a command's restart goes on from the branch it has.
    pushed: str | None = None


class Hold:
    """A stay held open by `Items.holding_open`: true when it was open as the hold began."""

    _QUERY = (
        "SELECT i.state_kind = ANY(%s) AND r.dispatch IS NOT DISTINCT FROM %s"
        " FROM sortyard.item AS i JOIN sortyard.item_run AS r"
        "   ON (r.workspace_id, r.item_id, r.sequence) = (i.workspace_id, i.id, i.sequence)"
        " WHERE i.workspace_id = %s AND i.id = %s FOR SHARE OF i"
    )

    def __init__(self, conn: Conn, args: tuple[Any, ...]) -> None:
        self._conn, self._args = conn, args
        self._open = self._asked()

    def __bool__(self) -> bool:
        return self._open

    @property
    def conn(self) -> Conn:
        """The hold's own connection, for a write that commits under its row lock."""
        return self._conn

    def still(self) -> bool:
        """Whether the stay is open and held open now, asked on the hold's own connection and
        transaction: an error when the connection, and with it the row's lock, was lost (a
        PostgreSQL restart or failover), so the workflow may have closed the stay since."""
        return self._open and self._asked()

    def _asked(self) -> bool:
        row = self._conn.execute(self._QUERY, self._args).fetchone()
        return bool(row and row[0])


_RERUNS_READY = False


def reruns_ready(conn: Conn) -> bool:
    """Whether the database keeps the re-run ledger (migration 0043); once seen, kept."""
    global _RERUNS_READY
    if not _RERUNS_READY:
        row = conn.execute("SELECT to_regclass('sortyard.check_rerun') IS NOT NULL").fetchone()
        _RERUNS_READY = bool(row and row[0])
    return _RERUNS_READY


class StoredReruns:
    """The CI adapter's re-run ledger (`sortyard.lane.github.Reruns`) in sortyard.check_rerun
    (migration 0043): it holds across looks at once, stays and kernel restarts. A claim is one
    transaction under the head's advisory lock, so two looks at once never both claim a run, nor
    claim past the head's limit. Before 0043 nothing is claimed (`unkept`): nothing is re-run."""

    def __init__(self, connect: Connect) -> None:
        self._connect = connect

    def kept(self, repository: str, head: str) -> dict[int, tuple[str, str]]:
        with self._connect() as conn:
            if not reruns_ready(conn):
                return {}
            rows = conn.execute(
                "SELECT run_id, name, status FROM sortyard.check_rerun"
                " WHERE repository = %s AND head = %s",
                (repository, head),
            ).fetchall()
        return {int(run): (str(name), str(status)) for run, name, status in rows}

    def claim(self, repository: str, head: str, run_id: int, name: str, most: int) -> str:
        with self._connect() as conn, conn.transaction():
            if not reruns_ready(conn):
                return "unkept"
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"sortyard.rerun:{repository}@{head}",),
            )
            if conn.execute(
                "SELECT 1 FROM sortyard.check_rerun WHERE repository = %s AND run_id = %s",
                (repository, run_id),
            ).fetchone():
                return "taken"
            row = conn.execute(
                "SELECT count(*) FROM sortyard.check_rerun WHERE repository = %s AND head = %s",
                (repository, head),
            ).fetchone()
            if row is not None and int(row[0]) >= most:
                return "full"
            inserted = conn.execute(
                "INSERT INTO sortyard.check_rerun (repository, run_id, head, name)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING run_id",
                (repository, run_id, head, name),
            ).fetchone()
        return "claimed" if inserted else "taken"

    def settle(self, repository: str, run_id: int, status: str) -> None:
        with self._connect() as conn:
            if reruns_ready(conn):
                conn.execute(
                    "UPDATE sortyard.check_rerun SET status = %s"
                    " WHERE repository = %s AND run_id = %s",
                    (status, repository, run_id),
                )


# The branch the item's own latest push record (the audit entry `record_worker_acts` writes of
# its Job's push) names, since the item was admitted: '' for a record that names none (pushed
# before records named the branch: unknown, never guessed), NULL for an item that pushed nothing.
PUSHED_BRANCH = (
    "(SELECT COALESCE(a.doc -> 'after' ->> 'branch', '') FROM sortyard.audit_log AS a"
    " WHERE a.workspace_id = i.workspace_id AND a.action = 'push'"
    "   AND a.doc -> 'object' ->> 'kind' = 'item' AND a.doc -> 'object' ->> 'id' = i.id"
    "   AND a.recorded_at >= i.created_at"
    " ORDER BY a.recorded_at DESC LIMIT 1)"
)


# What a review says of a finding.
_FINDING = ("key", "kind", "text", "repository", "file")

# The number of the attempt the item (`i`) is in, by the stay that began it (SY-DEC-049); NULL in
# its first.
ATTEMPT = (
    "(SELECT max((r.detail ->> 'start_over')::integer) FROM sortyard.item_run AS r"
    " WHERE r.workspace_id = i.workspace_id AND r.item_id = i.id AND r.detail ? 'start_over')"
)
# Where the item's (%(w)s, %(i)s) attempt began: its reviews and fixes of before are an earlier
# attempt's, on another branch, and say nothing of this one's.
_ATTEMPT_BEGAN = (
    "COALESCE((SELECT o.sequence FROM sortyard.item_run AS o"
    " WHERE o.workspace_id = %(w)s AND o.item_id = %(i)s AND o.detail ? 'start_over'"
    " ORDER BY (o.detail ->> 'start_over')::integer DESC, o.sequence LIMIT 1), 0)"
)


def attempt_branch(item: str, admission: int, attempt: int) -> str:
    """The branch of an item's later attempt (SY-DEC-049): its admission's, with its number."""
    return f"sy/{item}@a{admission}.{attempt}"


def legacy_branch(item: str) -> str:
    """The name `github.branch_of` gives with no admission known (a stand-in's)."""
    return f"sortyard/{item}"


#: A stay a person's accepting answer at a scope-growth stop sent the item to, marked with the
#: head it accepted (`item.SCOPE_ACCEPTED`, sy-scope-waive-carries-to-merge), as an SQL condition
#: on the run aliased `{a}`: the one place every read of that acceptance goes through.
_SCOPE_ACCEPTED_RUN = "{a}.cause = 'decision' AND {a}.detail ? 'scope_accepted'"


# Whether the ejection a merge_queue_head row `q` answered is spent: the item has entered a
# checking stay since (migration 0053), so its head went back through its checks.
_SPENT = (
    "(q.ejected_at IS NOT NULL AND EXISTS (SELECT 1 FROM sortyard.item_run AS s"
    " WHERE s.workspace_id = q.workspace_id AND s.item_id = q.item_id"
    "   AND s.sequence > q.ejected_at AND s.state IN ('checking', 'checking-after-fix')))"
)


class Items:
    def __init__(self, connect: Connect) -> None:
        self._connect = connect

    def spec(self, tenant: str, item: str) -> ItemSpec:
        """The item's spec, or `LookupError` for an item that was not admitted with one."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT i.title, s.lane, s.repository, s.base, s.needs, COALESCE(v.spec, s.spec),"
                f" {scope_of('s', scope_ready(conn))}, i.position, {PUSHED_BRANCH}, {ATTEMPT}"
                " FROM sortyard.item_spec AS s JOIN sortyard.item AS i"
                "   ON (i.workspace_id, i.id) = (s.workspace_id, s.item_id)"
                f"{latest_input('s', inputs_ready(conn))}"
                " WHERE s.workspace_id = %s AND s.item_id = %s",
                (tenant, item),
            ).fetchone()
        if row is None:
            raise LookupError(f"item {item!r} of {tenant!r} has no spec: it was not admitted")
        scope = scopes.of(row[6], row[2])
        return ItemSpec(
            tenant,
            item,
            row[0],
            row[1],
            row[2],
            row[3],
            tuple(row[4]),
            row[5],
            scope,
            row[7],
            row[8]
            if row[9] is None or is_command(row[5])
            else attempt_branch(item, int(row[7]), int(row[9])),
        )

    def open_stays(self) -> list[dict[str, Any]]:
        """Every open stay, oldest item first, shaped as the owner's call was: tenant, item,
        state, owner, dispatch, attempt, action, detail; and `entered_at`, `deadline`."""
        with self._connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(_OPEN_STAYS, (list(OPEN_KINDS),)).fetchall()

    def stay_open(self, tenant: str, item: str, dispatch: int) -> bool:
        """Whether the item's current stay is open and is the one of `dispatch`: a worker Job of
        any other dispatch belongs to a closed stay (SY-DEC-040 P11, plan item X2)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM sortyard.item AS i JOIN sortyard.item_run AS r"
                "   ON (r.workspace_id, r.item_id, r.sequence) = (i.workspace_id, i.id, i.sequence)"
                " WHERE i.workspace_id = %s AND i.id = %s AND i.state_kind = ANY(%s)"
                "   AND r.dispatch = %s",
                (tenant, item, list(OPEN_KINDS), dispatch),
            ).fetchone()
        return row is not None

    @contextmanager
    def holding_open(self, tenant: str, item: str, dispatch: int) -> Iterator[Hold]:
        """Whether the stay of `dispatch` is the item's open one (as `stay_open`: the `Hold` is
        true), with the item's row share-locked while the block runs: the workflow moves the
        item (an UPDATE of its row) only once the block is done, so the stay cannot close inside
        it. A token the block mints and hands to the stay's Job is handed while the stay is
        open, never across its closing (SY-DEC-040 P11, plan item X2). The lock goes with its
        connection (a restart or failover of PostgreSQL): `Hold.still` says whether it held."""
        with self._connect() as conn, conn.transaction():
            hold = Hold(conn, (list(OPEN_KINDS), dispatch, tenant, item))
            yield hold

    @contextmanager
    def serial(self, tenant: str, item: str) -> Iterator[None]:
        """Hold the item's lock (a session advisory lock) while the block runs: the lane's
        launches and observations of one item's worker Jobs run one at a time, in every process
        (SY-DEC-040 P11, plan item X2). Released when the block ends, or with its connection."""
        key = f"sortyard.worker:{tenant}/{item}"
        with self._connect() as conn:
            conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
            try:
                yield
            finally:
                conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))

    def command_tries(self, tenant: str, item: str, dispatch: int) -> list[dict[str, Any]]:
        """The tries of a command item before `dispatch`, the latest first
        (sy-command-restart-from-results): each one's dispatch, every report recorded of its Job
        (`reports`, the first recorded first; each pod's is its own, and the one the item's
        outcome was read from is marked `selected`), and whether a person asked it to start
        `fresh`."""
        with self._connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(
                "SELECT r.dispatch, r.detail -> 'fresh' = 'true'::jsonb AS fresh, ("
                "  SELECT coalesce(jsonb_agg(a.doc -> 'after' ORDER BY a.recorded_at), '[]'::jsonb)"
                "   FROM sortyard.audit_log AS a"
                "   WHERE a.workspace_id = r.workspace_id AND a.action = 'report'"
                "     AND a.doc -> 'object' ->> 'id' = r.item_id"
                "     AND a.doc -> 'after' ->> 'stage' = %(stage)s"
                # A Job is named for its dispatch (sortyard.lane.worker.job_name).
                "     AND a.doc -> 'after' ->> 'job' LIKE '%%-' || r.dispatch"
                "  ) AS reports"
                " FROM sortyard.item_run AS r"
                " WHERE r.workspace_id = %(w)s AND r.item_id = %(i)s AND r.state = %(state)s"
                "   AND r.dispatch < %(d)s ORDER BY r.sequence DESC",
                {
                    "w": tenant,
                    "i": item,
                    "d": dispatch,
                    "stage": COMMAND,
                    "state": COMMAND_STATE,
                },
            ).fetchall()

    def record_durations(self, repository: str, base: str, head: str, runs: Sequence[Any]) -> None:
        """Keep what the completed check runs `runs` (each with `id`, `name`, `seconds` and `at`,
        when it finished) of `repository`'s `head` on `base` took (migration 0024)."""
        kept = [(r.id, r.name, r.seconds, r.at) for r in runs if r.seconds is not None]
        if kept:
            with self._connect() as conn:
                record_durations(conn, repository, base, head, kept)

    def stay_detail(self, stay: Mapping[str, Any]) -> dict[str, Any] | None:
        """The saved detail of the open stay `stay` names (tenant, item, dispatch), as
        `open_stays` reads it (what `count_in_stay` wrote included); None when the item has
        left that stay (sy-merge-queue-v3: the merging limit's probe reads the queue state the
        observer's looks saved)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT r.detail" + _OPEN_STAY_FROM + " AND i.workspace_id = %s AND i.id = %s"
                " AND r.dispatch = %s",
                (list(OPEN_KINDS), str(stay["tenant"]), str(stay["item"]), int(stay["dispatch"])),
            ).fetchone()
        return None if row is None or not isinstance(row[0], dict) else dict(row[0])

    def queue_head(self, tenant: str, item: str, head: str) -> dict[str, Any] | None:
        """What the merge adapter kept of the item's `head` in GitHub's merge queue (migration
        0053), whatever stay or dispatch kept it, or None: nothing. `queued` (the merge group's
        commit, or None: never enqueued), `seen` (the removals GitHub had recorded at the
        enqueue), `removed` (an operator's removal, once seen) and `spent`: an ejection of the
        head was answered and the item has entered a checking stay since, so its enqueue is
        spent and the head, green again, may be enqueued again (sy-merge-queue-retry-reenqueue)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT q.queued, q.seen, q.removed, " + _SPENT + " AS spent"
                " FROM sortyard.merge_queue_head AS q"
                " WHERE q.workspace_id = %s AND q.item_id = %s AND q.head = %s",
                (tenant, item, head),
            ).fetchone()
        if row is None:
            return None
        queued, seen, removed, spent = row
        return {"queued": queued, "seen": seen, "removed": removed, "spent": bool(spent)}

    def keep_queue(
        self,
        tenant: str,
        item: str,
        head: str,
        kind: str,
        said: str | None = None,
        seen: int | None = None,
    ) -> None:
        """Keep what the merge adapter saw of the item's `head` in the merge queue (migration
        0053), by item and head, whatever stay the item is in: `queued` (enqueued, or found in
        the queue: `said` the merge group's commit, `seen` the removals before, kept from the
        first enqueue unless that enqueue was spent), `removed` (an operator's removal: `said`,
        kept for good) or `ejected` (an ejection answered, at the item's current sequence).

        `enqueuing` is kept before the enqueue is sent (sy-merge-queue-retry-reenqueue): the
        head as enqueued, its merge group not known yet ('') and `seen` the removals before, so
        a call that runs before the enqueue's own save (a retry in a new dispatch, the sender's
        stay closed) reads the head as enqueued and never sends it again. `refused` takes that
        back when GitHub answered that it did not take the head (only an `enqueuing` row's)."""
        if kind == "enqueuing":
            kind, said = "queued", ""
        if kind == "refused":
            sql = (
                "UPDATE sortyard.merge_queue_head SET queued = NULL, seen = NULL,"
                " updated_at = now()"
                " WHERE workspace_id = %(t)s AND item_id = %(i)s AND head = %(h)s"
                "   AND queued = ''"
            )
        elif kind == "queued":
            sql = (
                "INSERT INTO sortyard.merge_queue_head AS q"
                " (workspace_id, item_id, head, queued, seen) VALUES (%(t)s, %(i)s, %(h)s,"
                " %(said)s, %(seen)s)"
                " ON CONFLICT (workspace_id, item_id, head) DO UPDATE SET"
                "  queued = EXCLUDED.queued,"
                "  seen = CASE WHEN " + _SPENT + " THEN EXCLUDED.seen"
                "         ELSE COALESCE(q.seen, EXCLUDED.seen) END,"
                "  ejected_at = CASE WHEN " + _SPENT + " THEN NULL ELSE q.ejected_at END,"
                "  updated_at = now()"
            )
        elif kind == "removed":
            sql = (
                "INSERT INTO sortyard.merge_queue_head AS q"
                " (workspace_id, item_id, head, removed) VALUES (%(t)s, %(i)s, %(h)s, %(said)s)"
                " ON CONFLICT (workspace_id, item_id, head) DO UPDATE SET"
                "  removed = COALESCE(q.removed, EXCLUDED.removed), updated_at = now()"
            )
        elif kind == "ejected":
            sql = (
                "INSERT INTO sortyard.merge_queue_head AS q"
                " (workspace_id, item_id, head, ejected_at)"
                " SELECT i.workspace_id, i.id, %(h)s, i.sequence FROM sortyard.item AS i"
                " WHERE i.workspace_id = %(t)s AND i.id = %(i)s"
                " ON CONFLICT (workspace_id, item_id, head) DO UPDATE SET"
                "  ejected_at = COALESCE(q.ejected_at, EXCLUDED.ejected_at), updated_at = now()"
            )
        else:
            raise ValueError(f"no queue state {kind!r}")
        with self._connect() as conn:
            conn.execute(sql, {"t": tenant, "i": item, "h": head, "said": said, "seen": seen})

    def count_in_stay(
        self, stay: Mapping[str, Any], key: str, head: str, said: str | None
    ) -> int | None:
        """Add one to the count of `head` under `key` in the detail of the open stay `stay`
        names (tenant, item, dispatch), or reset it to zero when `said` is None; the count
        saved, which the next `open_stays` reads back (migration 0015). One statement, so two
        observations at once each count. None when the item has left that stay."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT sortyard.count_in_stay(%s, %s, %s, %s, %s, %s)",
                (str(stay["tenant"]), str(stay["item"]), int(stay["dispatch"]), key, head, said),
            ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def last_green_check(self, tenant: str, item: str) -> dict[str, Any] | None:
        """The most recent green CI outcome, including its exact head and pull request: a check
        stay's green, or a fix's checks-green (a no-change on a head whose required checks
        passed, read by the CI adapter: sy-no-change-green-to-review), which carries the same."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT r.detail FROM sortyard.item_run AS r"
                " JOIN sortyard.event AS e ON e.id = r.event_id"
                " WHERE (r.workspace_id, r.item_id) = (%s, %s)"
                " AND ((r.from_state IN ('checking', 'checking-after-fix')"
                "       AND e.doc->'facts'->>'outcome' = 'green')"
                "   OR (r.from_state IN ('fixing', 'fixing-checks')"
                "       AND e.doc->'facts'->>'outcome' = 'checks-green'))"
                " AND r.cause = 'outcome'"
                " ORDER BY r.sequence DESC LIMIT 1",
                (tenant, item),
            ).fetchone()
        return None if row is None else row[0]

    def reviewed_head(self, tenant: str, item: str, head: str) -> str | None:
        """The head the item's last review gave a verdict on: what a verify round of `head`
        judges new findings against (SY-DEC-041); `head` itself when nothing was added since.
        That review is the last closed reviewing run that is a full review (`recorded` null: a
        verify round follows only a full review that gave a verdict) or a verify round with its
        report (`fixed`, kept on the run as it closed); a verify stay that ended with no report
        is passed over. `head` is unused: the caller compares."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT detail->>'head' FROM sortyard.item_run"
                " WHERE workspace_id = %s AND item_id = %s AND state = 'reviewing'"
                "   AND left_at IS NOT NULL"
                "   AND (detail ? 'fixed' OR detail->'recorded' = 'null'::jsonb)"
                " ORDER BY sequence DESC LIMIT 1",
                (tenant, item),
            ).fetchone()
        return None if row is None or not row[0] else str(row[0])

    def reviewed_commit(self, tenant: str, item: str) -> str | None:
        """The commit the item's last review gave its verdict on (trust T2): the head of the
        stay a reviewing stay left for with the outcome approved or findings, as the ledger
        recorded that transition. A review of a fix's diff the rule fix-diff-review held for a
        person counts once a person's closing answer (waive) that names that hold (its stay, as
        `closed.held`) ended it: the person accepted that head, so the merge does not
        send it back to a review that would hold it again. So does a person's accepting answer
        at a scope-growth stop (sy-scope-waive-carries-to-merge): the head it accepted, as the
        stay it went on to marks it (`scope_accepted`). None when no review gave a verdict."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT head FROM ("
                "  SELECT r.sequence, r.detail->>'head' AS head FROM sortyard.item_run AS r"
                "  JOIN sortyard.event AS e ON e.id = r.event_id"
                "  WHERE r.workspace_id = %(w)s AND r.item_id = %(i)s"
                "    AND r.from_state = 'reviewing' AND r.cause = 'outcome'"
                "    AND e.doc->'facts'->>'outcome' IN ('approved', 'findings')"
                "  UNION ALL"
                "  SELECT a.sequence, h.detail->>'head' FROM sortyard.item_run AS h"
                "  JOIN sortyard.item_run AS a"
                "    ON a.workspace_id = h.workspace_id AND a.item_id = h.item_id"
                "   AND a.sequence > h.sequence"
                "   AND a.detail->'closed'->'held' = to_jsonb(h.sequence)"
                "  WHERE h.workspace_id = %(w)s AND h.item_id = %(i)s"
                "    AND h.from_state = 'reviewing' AND h.detail->>'rule' = %(rule)s"
                "    AND a.detail->'closed'->>'answer' = ANY(%(closing)s)"
                "  UNION ALL"
                "  SELECT s.sequence, s.detail->>'scope_accepted' FROM sortyard.item_run AS s"
                "  WHERE s.workspace_id = %(w)s AND s.item_id = %(i)s"
                "    AND " + _SCOPE_ACCEPTED_RUN.format(a="s") + ""
                ") AS verdict WHERE sequence > " + _ATTEMPT_BEGAN + ""
                " ORDER BY sequence DESC LIMIT 1",
                {"w": tenant, "i": item, "rule": FIX_DIFF_RULE, "closing": list(CLOSING)},
            ).fetchone()
        return None if row is None or not row[0] else str(row[0])

    def refused_head(self, tenant: str, item: str) -> str | None:
        """The head of the item's last closed review when it was refused (its outcome
        `refused`, as the ledger recorded the transition out of it), or None: no review closed,
        or the last one ended any other way (sy-plain-retry-fresh-review). The review that
        follows a refusal of its own head is briefed plainly."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT e.doc->'facts'->>'outcome', r.detail->>'head'"
                " FROM sortyard.item_run AS r JOIN sortyard.event AS e ON e.id = r.event_id"
                " WHERE r.workspace_id = %s AND r.item_id = %s AND r.from_state = 'reviewing'"
                " ORDER BY r.sequence DESC LIMIT 1",
                (tenant, item),
            ).fetchone()
        if row is None or row[0] != "refused" or not row[1]:
            return None
        return str(row[1])

    def briefed(self, tenant: str, item: str, dispatch: int, brief: str) -> None:
        """Record on the open stay of `dispatch` the brief its Job is given (`brief`: plain),
        which the runs API serves with the stay's detail (migration 0055)."""
        with self._connect() as conn:
            conn.execute(
                "SELECT sortyard.brief_on_stay(%s, %s, %s, %s)", (tenant, item, dispatch, brief)
            )

    def late_stats(self, tenant: str, item: str, dispatch: int, stats: Mapping[str, int]) -> None:
        """Keep a Job's cleaned stats on the stay of `dispatch` that ended before the Job's
        result was read (migration 0059): once, and never on an open stay, whose outcome brings
        its own. Before 0059 none are kept, as before it, and collection goes on."""
        with self._connect() as conn:
            if late_stats_ready(conn):
                conn.execute(
                    "SELECT sortyard.stats_on_stay(%s, %s, %s, %s)",
                    (tenant, item, dispatch, Jsonb(dict(stats))),
                )

    def last_findings(self, tenant: str, item: str) -> list[dict[str, Any]]:
        """The findings the item's last review sent to a fix (key, kind, text), as the ledger
        recorded that transition: what a review of the fix's diff checks the fix answers (rule
        fix-diff-review). A review that rule held counts: a person's direct sends its held
        findings to the fix, so the review after that fix checks those. Empty when no review
        sent findings to a fix, or when the last verdict was an approval (commits after it are
        no fix: their review is an ordinary one). Empty too when a person's accepting answer at
        a scope-growth stop came after it (sy-scope-waive-carries-to-merge): that hold's
        findings were the growth, now accepted, never findings a later fix answers. With them
        what a plain retry since that verdict raised that blocks (`item.RAISED`, SY-DEC-049):
        no verdict, so the normal review after it is asked of each, under a key of its own."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT findings, sequence FROM ("
                "  SELECT r.sequence, r.detail->'findings' AS findings"
                "  FROM sortyard.item_run AS r"
                "  JOIN sortyard.event AS e ON e.id = r.event_id"
                "  WHERE r.workspace_id = %(w)s AND r.item_id = %(i)s"
                "    AND r.from_state = 'reviewing' AND r.cause = 'outcome'"
                "    AND e.doc->'facts'->>'outcome' IN ('approved', 'findings',"
                "  'unanswered-after-fix')"
                "  UNION ALL"
                "  SELECT s.sequence, NULL FROM sortyard.item_run AS s"
                "  WHERE s.workspace_id = %(w)s AND s.item_id = %(i)s"
                "    AND " + _SCOPE_ACCEPTED_RUN.format(a="s") + ""
                ") AS verdict WHERE sequence > " + _ATTEMPT_BEGAN + ""
                " ORDER BY sequence DESC LIMIT 1",
                {"w": tenant, "i": item},
            ).fetchone()
            raised = conn.execute(
                "SELECT detail->'raised' FROM sortyard.item_run"
                " WHERE workspace_id = %(w)s AND item_id = %(i)s AND state = 'reviewing'"
                "   AND jsonb_typeof(detail->'raised') = 'array' AND sequence >= %(s)s"
                "   AND sequence > " + _ATTEMPT_BEGAN + " ORDER BY sequence",
                {"w": tenant, "i": item, "s": row[1] if row else 0},
            ).fetchall()
        found: list[dict[str, str]] = []
        for listed in [row[0] if row else None, *(r[0] for r in raised)]:  # an approval's: none
            before = {f["key"] for f in found}  # one report's keys are its own
            for f in listed if isinstance(listed, list) else []:
                if not isinstance(f, dict) or not f.get("key"):
                    continue
                kept = {k: str(f[k]) for k in ("key", "kind", "text") if f.get(k) is not None}
                key, n = kept["key"], 1
                while kept["key"] in before:
                    n += 1
                    kept["key"] = f"{key}#{n}"
                found.append(kept)
        return found

    def fix_answers(self, tenant: str, item: str) -> dict[str, str]:
        """Why the item's last fix answered each finding it was handed as it did, in its own
        words by the finding's key: what a review of a fix that changed nothing checks."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT f.detail->'findings', r.detail->'answers'->'reasons'"
                " FROM sortyard.item_run AS r JOIN sortyard.item_run AS f"
                "   ON (f.workspace_id, f.item_id, f.sequence)"
                "    = (r.workspace_id, r.item_id, r.sequence - 1)"
                " WHERE r.workspace_id = %(w)s AND r.item_id = %(i)s AND r.from_state = 'fixing'"
                "   AND r.cause = 'outcome' AND r.sequence > " + _ATTEMPT_BEGAN + ""
                " ORDER BY r.sequence DESC LIMIT 1",
                {"w": tenant, "i": item},
            ).fetchone()
        if row is None or not isinstance(row[0], list) or not isinstance(row[1], dict):
            return {}
        # As the launcher listed them to the fix (`answers`): those with a key, by their place.
        keys = [str(f["key"]) for f in row[0] if isinstance(f, dict) and f.get("key")]
        return {keys[int(n)]: str(why) for n, why in row[1].items() if int(n) < len(keys)}

    def earlier_attempts(self, tenant: str, item: str) -> list[dict[str, Any]]:
        """The item's attempts before the one it is in (SY-DEC-049), oldest first: each one's
        number and every finding its reviews gave, noticed ones too, read from the stay each
        review led to and its own run. Two reviews may use one key for different problems, so
        each finding is kept with the number of its review (`review`); only the same finding
        given again word for word is listed once. Empty in an item's first attempt."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT (r.detail->>'start_over')::integer,"
                "       r.from_state IS NOT DISTINCT FROM 'reviewing', r.detail->'findings',"
                "       r.detail->'noticed', b.detail->'raised', b.detail->'noticed',"
                "       b.detail->'outside'"
                " FROM sortyard.item_run AS r LEFT JOIN sortyard.item_run AS b"
                "   ON (b.workspace_id, b.item_id, b.sequence)"
                "    = (r.workspace_id, r.item_id, r.sequence - 1)"
                " WHERE r.workspace_id = %s AND r.item_id = %s ORDER BY r.sequence",
                (tenant, item),
            ).fetchall()
        attempts: list[dict[str, Any]] = [{"attempt": 1, "findings": []}]
        seen: list[dict[str, str]] = []
        review = 0
        for began, reviewed, *lists in rows:
            if began is not None and began > attempts[-1]["attempt"]:
                attempts.append({"attempt": began, "findings": []})
                seen, review = [], 0
            if not reviewed or not any(isinstance(each, list) and each for each in lists):
                continue
            review += 1
            for n, listed in enumerate(lists):
                for f in listed if isinstance(listed, list) else []:
                    said = {k: str(f[k]) for k in _FINDING if f.get(k) is not None}
                    if said in seen:
                        continue
                    seen.append(said)
                    noticed = {"noticed": True} if n not in (0, 2) else {}
                    attempts[-1]["findings"].append({"review": review, **said, **noticed})
        return attempts[:-1]

    def fix_rounds(self, tenant: str, item: str) -> list[dict[str, Any]]:
        """The item's fix rounds of review findings since it last went back to its designer
        from a review (sy-repeat-finding-redesign), oldest first: each round's first fixing
        stay's sequence and the findings it was handed (key, kind, text). A round is the fixing
        stays between two reviews: a fix interrupted and resumed (a capacity wait, a person's
        continue, a new attempt of the same dispatch) is one round, however many stays it took."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT r.sequence, r.state, r.detail->'findings' FROM sortyard.item_run AS r"
                " WHERE r.workspace_id = %(w)s AND r.item_id = %(i)s"
                "   AND r.state IN ('fixing', 'reviewing')"
                "   AND r.sequence > COALESCE((SELECT max(d.sequence) FROM sortyard.item_run AS d"
                "     WHERE d.workspace_id = %(w)s AND d.item_id = %(i)s"
                "       AND d.state = 'designing' AND d.from_state = 'reviewing'), 0)"
                "   AND r.sequence > " + _ATTEMPT_BEGAN + ""
                " ORDER BY r.sequence",
                {"w": tenant, "i": item},
            ).fetchall()
        rounds: list[dict[str, Any]] = []
        open_round = False
        for sequence, state, found in rows:
            if state != "fixing":
                open_round = False
                continue
            if not open_round:
                rounds.append({"sequence": int(sequence), "findings": []})
                open_round = True
            keys = {f["key"] for f in rounds[-1]["findings"]}
            for f in found if isinstance(found, list) else []:
                if isinstance(f, dict) and f.get("key") and str(f["key"]) not in keys:
                    keys.add(str(f["key"]))
                    rounds[-1]["findings"].append(
                        {k: str(f[k]) for k in ("key", "kind", "text") if f.get(k) is not None}
                    )
        return rounds

    def scope_accepted(self, tenant: str, item: str) -> bool:
        """Whether the item's last verdict is a person's accepting answer at a scope-growth stop
        (sy-scope-waive-carries-to-merge): no review gave one since. A review of a later fix's
        diff is then told that fix's growth and judges it as any fix's (the scope-growth rule),
        though no findings went to the fix."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT accepted FROM ("
                "  SELECT r.sequence, false AS accepted FROM sortyard.item_run AS r"
                "  JOIN sortyard.event AS e ON e.id = r.event_id"
                "  WHERE r.workspace_id = %(w)s AND r.item_id = %(i)s"
                "    AND r.from_state = 'reviewing' AND r.cause = 'outcome'"
                "    AND e.doc->'facts'->>'outcome' IN ('approved', 'findings',"
                "  'unanswered-after-fix')"
                "  UNION ALL"
                "  SELECT s.sequence, true FROM sortyard.item_run AS s"
                "  WHERE s.workspace_id = %(w)s AND s.item_id = %(i)s"
                "    AND " + _SCOPE_ACCEPTED_RUN.format(a="s") + ""
                ") AS verdict WHERE sequence > " + _ATTEMPT_BEGAN + ""
                " ORDER BY sequence DESC LIMIT 1",
                {"w": tenant, "i": item},
            ).fetchone()
        return bool(row and row[0])

    def last_scope_growth(self, tenant: str, item: str) -> list[dict[str, Any]]:
        """The scope growth (sy-repeat-finding-redesign, CASE 2) the pushes of every fix round
        since the item's diff was last approved (its last review whose recorded outcome is
        approved, whatever state the table sends an approval to, and whatever moved it there:
        an approval the progress guard redirects to a decision, cause no-progress, is still
        recorded as approved: sy-scope-growth-cutoff-review-first; or a person's closing
        answer at a scope-growth stop, which accepts the growth reported up to it:
        sy-scope-waive-carries-to-merge) found, as their outcomes recorded it, one entry per
        round's entry (an id already given out gets the later round's ordinal appended, counted
        up until no other entry has it): a review of a fix's diff covers every fix since, so it
        is told of all of their growth. Empty when none."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT r.detail->'scope_growth' FROM sortyard.item_run AS r"
                " WHERE r.workspace_id = %(w)s AND r.item_id = %(i)s AND r.from_state = 'fixing'"
                "   AND r.cause = 'outcome'"
                "   AND r.sequence > COALESCE((SELECT max(a.sequence) FROM sortyard.item_run AS a"
                "     WHERE a.workspace_id = %(w)s AND a.item_id = %(i)s"
                "       AND ((a.from_state = 'reviewing'"
                "           AND EXISTS (SELECT 1 FROM sortyard.event AS e WHERE e.id = a.event_id"
                "             AND e.doc->'facts'->>'outcome' = 'approved'))"
                "         OR (" + _SCOPE_ACCEPTED_RUN.format(a="a") + "))), 0)"
                "   AND r.sequence > " + _ATTEMPT_BEGAN + ""
                " ORDER BY r.sequence",
                {"w": tenant, "i": item},
            ).fetchall()
        # A fix round's scan keys its entries by kind and path, so two rounds that each add a
        # retry to the same file report the same id: the later round's entry keeps its own id
        # (its round's ordinal appended), never collapsed into the earlier one's, so accepting
        # the first is not accepting the second.
        # The suffix is checked against every id already given out, real or suffixed, and
        # counted up until it is free: a file whose own name ends in `#round-2` never makes an
        # entry share an id with another, so none is dropped (each round's entries are distinct
        # by kind and path, its `unlisted` one aside, which is kept the same way).
        seen: dict[str, dict[str, Any]] = {}
        for n, (found,) in enumerate(rows, start=1):
            for e in found if isinstance(found, list) else []:
                if not isinstance(e, dict):
                    continue
                key, again = str(e.get("id")), 1
                while key in seen:
                    key = f"{e.get('id')}#round-{n}" + (f".{again}" if again > 1 else "")
                    again += 1
                seen[key] = {**e, "id": key}
        return list(seen.values())

    def pending_redesign(self, tenant: str, item: str) -> dict[str, Any] | None:
        """The detail a review's `repeat-finding` sent the item back to its designer with
        (sy-repeat-finding-redesign, CASE 1), while that redesign is not yet built: the item has
        not entered building since. None otherwise. What keeps a revised redesign a redesign."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT r.detail FROM sortyard.item_run AS r"
                " WHERE r.workspace_id = %(w)s AND r.item_id = %(i)s"
                "   AND r.state = 'designing' AND r.from_state = 'reviewing'"
                "   AND r.detail->>'rule' = 'repeat-finding'"
                "   AND NOT EXISTS (SELECT 1 FROM sortyard.item_run AS b"
                "     WHERE b.workspace_id = r.workspace_id AND b.item_id = r.item_id"
                "       AND b.state = 'building' AND b.sequence > r.sequence)"
                " ORDER BY r.sequence DESC LIMIT 1",
                {"w": tenant, "i": item},
            ).fetchone()
        return dict(row[0]) if row and isinstance(row[0], dict) else None

    def design_revisions(self, tenant: str, item: str) -> list[int]:
        """The dispatches of the item's design reviews that asked for a revision (a stay of
        `design-review` left on its outcome for `designing`), oldest first, since its rounds last
        started again: its last build (a design agreed and built) or a person's `direct`
        (sy-design-routing-narrow). Read from the item's history, so neither a capacity wait nor
        a designer dispatched again resets the count. References only: the reviews' text stays
        on their dispatches' kept logs (R7)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT p.dispatch FROM sortyard.item_run AS r"
                " JOIN sortyard.item_run AS p ON p.workspace_id = r.workspace_id"
                "   AND p.item_id = r.item_id AND p.sequence = r.sequence - 1"
                " WHERE r.workspace_id = %(w)s AND r.item_id = %(i)s"
                "   AND r.from_state = 'design-review' AND r.cause = 'outcome'"
                "   AND r.state = 'designing' AND p.dispatch IS NOT NULL"
                "   AND r.sequence > COALESCE((SELECT max(b.sequence) FROM sortyard.item_run AS b"
                "     WHERE b.workspace_id = r.workspace_id AND b.item_id = r.item_id"
                "       AND (b.state = 'building'"
                "            OR b.detail->'answered'->>'answer' = 'direct')), 0)"
                " ORDER BY r.sequence",
                {"w": tenant, "i": item},
            ).fetchall()
        return [int(row[0]) for row in rows]

    def record_probe(self, record: ProbeRecord) -> None:
        """The preflight's result sink: one row per item, dispatch and need."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sortyard.probe_result"
                " (workspace_id, item_id, lane, dispatch, need, passed, output)"  # its fields
                " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (workspace_id, item_id, dispatch, need) DO UPDATE SET"
                " lane = EXCLUDED.lane, passed = EXCLUDED.passed, output = EXCLUDED.output,"
                " recorded_at = now()",
                astuple(record),
            )

    def probe_results(self, tenant: str, item: str) -> list[ProbeRecord]:
        """Every probe result recorded for the item, by dispatch."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT lane, dispatch, need, passed, output FROM sortyard.probe_result"
                " WHERE workspace_id = %s AND item_id = %s ORDER BY dispatch, recorded_at, need",
                (tenant, item),
            ).fetchall()
        return [ProbeRecord(tenant, item, *row) for row in rows]


_GAP = (
    "SELECT g.id, g.workspace_id, g.lane, g.need, g.resolver, g.output, g.open"
    " FROM sortyard.capability_gap AS g"
)


class PgGapRegistry:
    """`GapRegistry` in Postgres: gap items outlive the process and are shared by every one."""

    def __init__(self, connect: Connect) -> None:
        self._connect = connect

    def _gap(self, conn: Conn, row: tuple[Any, ...]) -> GapItem:
        items = conn.execute(
            "SELECT item_id FROM sortyard.capability_gap_item WHERE gap_id = %s ORDER BY position",
            (row[0],),
        ).fetchall()
        gap_id, tenant, lane, need, resolver, output, is_open = row
        linked = tuple(each[0] for each in items)
        return GapItem(gap_id, tenant, lane, need, resolver, output, linked, is_open)

    def open_or_link(
        self, *, tenant: str, lane: str, need: str, resolver: str, output: str, item: str
    ) -> GapItem:
        with self._connect() as conn:
            # The unique index on open gap items makes the insert find the open one instead.
            row = conn.execute(
                "INSERT INTO sortyard.capability_gap (workspace_id, lane, need, resolver, output)"
                " VALUES (%s, %s, %s, %s, %s)"
                " ON CONFLICT (workspace_id, lane, need) WHERE open"
                " DO UPDATE SET need = EXCLUDED.need"
                " RETURNING id, workspace_id, lane, need, resolver, output, open",
                (tenant, lane, need, resolver, output),
            ).fetchone()
            assert row is not None
            conn.execute(
                "INSERT INTO sortyard.capability_gap_item (gap_id, workspace_id, item_id)"
                " VALUES (%s, %s, %s)"
                " ON CONFLICT (gap_id, item_id) DO UPDATE SET waiting = true",
                (row[0], tenant, item),
            )
            return self._gap(conn, row)

    def get(self, gap_id: str) -> GapItem:
        with self._connect() as conn:
            row = conn.execute(_GAP + " WHERE g.id = %s", (gap_id,)).fetchone()
            if row is None:
                raise KeyError(gap_id)
            return self._gap(conn, row)

    def note(self, gap_id: str, text: str) -> GapItem:
        with self._connect() as conn:
            conn.execute(
                "UPDATE sortyard.capability_gap SET output = CASE WHEN output = '' THEN %s"
                " ELSE output || E'\\n' || %s END"
                " WHERE id = %s AND open AND strpos(output, %s) = 0",
                (text, text, gap_id, text),
            )
        return self.get(gap_id)

    def close(self, gap_id: str) -> GapItem:
        with self._connect() as conn:
            conn.execute(
                "UPDATE sortyard.capability_gap SET open = false, closed_at = now()"
                " WHERE id = %s AND open",
                (gap_id,),
            )
        return self.get(gap_id)

    def _many(self, sql: str, params: tuple[Any, ...] = ()) -> tuple[GapItem, ...]:
        with self._connect() as conn:
            rows = conn.execute(_GAP + sql, params).fetchall()
            return tuple(self._gap(conn, row) for row in rows)

    def for_item(self, tenant: str, item: str) -> tuple[GapItem, ...]:
        return self._many(
            " JOIN sortyard.capability_gap_item AS l ON l.gap_id = g.id"
            " WHERE l.workspace_id = %s AND l.item_id = %s AND l.waiting ORDER BY l.position",
            (tenant, item),
        )

    def settle(self, tenant: str, item: str, keep: Collection[str] = ()) -> None:
        mine = "workspace_id = %s AND item_id = %s AND NOT gap_id = ANY(%s)"
        still_open = "gap_id IN (SELECT id FROM sortyard.capability_gap WHERE open)"
        with self._connect() as conn:
            # An open gap item the item no longer needs loses the link; a closed one keeps it
            # as its record, and the item just stops waiting on it.
            conn.execute(
                f"DELETE FROM sortyard.capability_gap_item WHERE {mine} AND {still_open}",
                (tenant, item, list(keep)),
            )
            conn.execute(
                f"UPDATE sortyard.capability_gap_item SET waiting = false WHERE {mine}",
                (tenant, item, list(keep)),
            )

    def all(self) -> tuple[GapItem, ...]:
        """Every gap item, open and closed, in the order they were opened."""
        return self._many(" ORDER BY g.opened_at, length(g.id), g.id")


# A worker Job's log (migration 0026; owner intent I123, the job-log addendum): what each
# container of a dispatch's Jobs printed, masked once as it is written (sortyard.redaction).

#: The most a dispatch's log keeps, in bytes of text; past it one marker line ends the log.
LOG_CAP = 2 * 1024 * 1024
LOG_TRUNCATED = f"[log truncated: the dispatch printed more than {LOG_CAP // 1024 // 1024} MiB]"
#: The container a line Sortyard itself wrote is filed under (the truncation marker).
LOG_SELF = "sortyard"
#: The most bytes of one line the kernel itself notes on a dispatch's log (`JobLogs.note`): kept
#: past the cap, beside what the dispatch printed, so it is bounded on its own.
NOTE_CAP = 4096
#: The most lines one read of a log (getItemLog) answers.
LOG_PAGE = 1000
#: The owners whose stays run worker Jobs (sortyard.lane.worker: the executor and reviewer, and
#: the command runner, sy-command-runs).
WORKER_OWNERS = ("executor", "reviewer", "command-runner")

#: The most pods one dispatch keeps whole results apart from its log for (`JobLogs.keep_result`):
#: one per pod of its chain with room to spare; past it a further one is refused, so that Job is
#: not collected and is kept (R4), never released with its result unkept.
RESULTS_KEPT = 16

_LOGS_READY = False
_TRACES_READY = False
_RESULTS_READY = False

#: Where a Job's container log was kept to: the time of its last kept printed line, and how
#: many kept printed lines have that time.
Cursor = tuple[Any, int]


def logs_ready(conn: Conn) -> bool:
    """Whether the database keeps Job logs (migration 0026); once seen, kept."""
    global _LOGS_READY
    if not _LOGS_READY:
        row = conn.execute("SELECT to_regclass('sortyard.job_log_line') IS NOT NULL").fetchone()
        _LOGS_READY = bool(row and row[0])
    return _LOGS_READY


def results_ready(conn: Conn) -> bool:
    """Whether a dispatch's log row keeps whole results apart (migration 0056); once seen, kept."""
    global _RESULTS_READY
    if not _RESULTS_READY:
        row = conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = 'sortyard'"
            " AND table_name = 'job_log' AND column_name = 'results'"
        ).fetchone()
        _RESULTS_READY = row is not None
    return _RESULTS_READY


_LATE_STATS_READY = False


def late_stats_ready(conn: Conn) -> bool:
    """Whether a stay that ended can still be given its Job's stats (migration 0059); once
    seen, kept."""
    global _LATE_STATS_READY
    if not _LATE_STATS_READY:
        row = conn.execute(
            "SELECT to_regprocedure('sortyard.stats_on_stay(text, text, integer, jsonb)')"
            " IS NOT NULL"
        ).fetchone()
        _LATE_STATS_READY = bool(row and row[0])
    return _LATE_STATS_READY


def traces_ready(conn: Conn) -> bool:
    """Whether the database keeps what traces are built from (migration 0027); once seen, kept."""
    global _TRACES_READY
    if not _TRACES_READY:
        row = conn.execute("SELECT to_regclass('sortyard.trace_job') IS NOT NULL").fetchone()
        _TRACES_READY = bool(row and row[0])
    return _TRACES_READY


_PARTS_READY = False


def parts_ready(conn: Conn) -> bool:
    """Whether the database keeps which spans of a running item were sent (migration 0031);
    once seen, kept."""
    global _PARTS_READY
    if not _PARTS_READY:
        row = conn.execute("SELECT to_regclass('sortyard.trace_part_sent') IS NOT NULL").fetchone()
        _PARTS_READY = bool(row and row[0])
    return _PARTS_READY


_COUNTED_READY = False


def counted_ready(conn: Conn) -> bool:
    """Whether the database keeps which parts of an item the meter counted (migration 0044);
    once seen, kept."""
    global _COUNTED_READY
    if not _COUNTED_READY:
        row = conn.execute(
            "SELECT to_regclass('sortyard.metric_part_counted') IS NOT NULL"
        ).fetchone()
        _COUNTED_READY = bool(row and row[0])
    return _COUNTED_READY


def _open_log(conn: Conn, tenant: str, item: str, dispatch: int) -> None:
    """The dispatch's log row, with the item's trace id from 0027 on (I123, traces)."""
    if traces_ready(conn):
        conn.execute(
            "INSERT INTO sortyard.job_log (workspace_id, item_id, dispatch, trace_id)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (tenant, item, dispatch, trace_ids.trace_id(tenant, item)),
        )
    else:
        conn.execute(
            "INSERT INTO sortyard.job_log (workspace_id, item_id, dispatch)"
            " VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (tenant, item, dispatch),
        )


@dataclass(frozen=True)
class LogState:
    """Where a dispatch's log stands: `done` once nothing more is kept (ended, or cut at the
    cap), the Jobs read to the end after they ended (`drained`), and whether it was cut."""

    done: bool
    drained: tuple[str, ...] = ()
    #: Cut at the cap (`LOG_CAP`, with its marker line): what came after is not kept by design.
    truncated: bool = False
    #: Whether logs are kept at all (migration 0026 applied): before it none is, and none lost.
    kept: bool = True


_KEY = "(workspace_id, item_id, dispatch) = (%s, %s, %s)"


class JobLogs:
    """The kernel's writer of Job logs. Every call opens its own connection, and before
    migration 0026 does nothing: no log is kept and none is unfinished."""

    def __init__(self, connect: Connect, cap: int = LOG_CAP) -> None:
        self._connect, self._cap = connect, cap

    def open(self, tenant: str, item: str, dispatch: int) -> None:
        """The dispatch runs worker Jobs: its log exists, empty until a line is kept."""
        with self._connect() as conn:
            if logs_ready(conn):
                _open_log(conn, tenant, item, dispatch)

    def unfinished(self) -> list[tuple[str, str, int]]:
        """Every dispatch whose log has not ended, oldest item first."""
        with self._connect() as conn:
            if not logs_ready(conn):
                return []
            rows = conn.execute(
                "SELECT workspace_id, item_id, dispatch FROM sortyard.job_log"
                " WHERE complete_at IS NULL ORDER BY workspace_id, item_id, dispatch"
            ).fetchall()
        return [(str(t), str(i), int(d)) for t, i, d in rows]

    def state(self, tenant: str, item: str, dispatch: int) -> LogState:
        with self._connect() as conn:
            if not logs_ready(conn):
                return LogState(True, kept=False)
            row = conn.execute(
                "SELECT truncated OR complete_at IS NOT NULL, drained, truncated"
                f" FROM sortyard.job_log WHERE {_KEY}",
                (tenant, item, dispatch),
            ).fetchone()
        if row is None:
            return LogState(True)
        return LogState(bool(row[0]), tuple(row[1]), bool(row[2]))

    def cursors(self, tenant: str, item: str, dispatch: int, job: str) -> dict[str, Cursor]:
        """By container of the Job: where its log was kept to."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT container, at, seen FROM sortyard.job_log_cursor"
                f" WHERE {_KEY} AND job = %s",
                (tenant, item, dispatch, job),
            ).fetchall()
        return {str(name): (at, int(seen)) for name, at, seen in rows}

    def keep(
        self,
        tenant: str,
        item: str,
        dispatch: int,
        job: str,
        container: str,
        was: Cursor | None,
        lines: Sequence[tuple[Any, str]],
        now: Cursor,
    ) -> int:
        """Keep `lines` (time, text already masked) the container of the Job printed after
        `was`, and move its cursor to `now`, in one transaction; nothing when the cursor is no
        longer `was` (another collector kept them) or the log is done. Past the cap one marker
        line is kept and the log is done. How many lines were kept."""
        key = (tenant, item, dispatch)
        with self._connect() as conn:
            if not logs_ready(conn):
                return 0
            _open_log(conn, *key)
            row = conn.execute(
                "SELECT lines, bytes, truncated OR complete_at IS NOT NULL FROM sortyard.job_log"
                f" WHERE {_KEY} FOR UPDATE",
                key,
            ).fetchone()
            assert row is not None
            count, size, done = row
            held = conn.execute(
                f"SELECT at, seen FROM sortyard.job_log_cursor WHERE {_KEY} AND job = %s"
                " AND container = %s",
                (*key, job, container),
            ).fetchone()
            if done or (None if held is None else (held[0], int(held[1]))) != was:
                return 0
            kept: list[tuple[int, str, Any, str]] = []
            truncated = False
            for at, text in lines:
                if size + len(text.encode()) > self._cap:
                    kept.append((count + len(kept) + 1, LOG_SELF, at, LOG_TRUNCATED))
                    truncated = True
                    break
                size += len(text.encode())
                kept.append((count + len(kept) + 1, container, at, text))
            with conn.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO sortyard.job_log_line"
                    " (workspace_id, item_id, dispatch, seq, container, at, text)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    [(*key, *line) for line in kept],
                )
            conn.execute(
                "INSERT INTO sortyard.job_log_cursor"
                " (workspace_id, item_id, dispatch, job, container, at, seen)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (workspace_id, item_id, dispatch, job, container)"
                " DO UPDATE SET at = EXCLUDED.at, seen = EXCLUDED.seen",
                (*key, job, container, *now),
            )
            conn.execute(
                f"UPDATE sortyard.job_log SET lines = %s, bytes = %s, truncated = %s WHERE {_KEY}",
                (count + len(kept), size, truncated, *key),
            )
            return len(kept)

    def keep_result(
        self, tenant: str, item: str, dispatch: int, source: str, named: str, body: str | None
    ) -> bool:
        """Keep, in the dispatch's own row apart from the log and its cap
        (sy-whole-result-kept-apart), what the pod `source` (`job/pod`) said of its whole
        result: the sha256 `named` its own termination message names, and `body`, the
        full-result line it printed whose digest that is (verified here), or None when it
        printed none that matches (the result is unavailable: a person decides, R9). Whether it
        is kept, now or before: False (the row cannot take it) means it is not collected, and
        the Job is kept (R4)."""
        if body is not None and hashlib.sha256(body.encode()).hexdigest() != named:
            body = None  # never a result that is not the one named
        key = (tenant, item, dispatch)
        with self._connect() as conn:
            if not logs_ready(conn) or not results_ready(conn):
                return False
            _open_log(conn, *key)
            row = conn.execute(
                f"SELECT results FROM sortyard.job_log WHERE {_KEY} FOR UPDATE", key
            ).fetchone()
            held = dict(row[0] or {}) if row is not None else {}
            was = held.get(source)
            if isinstance(was, Mapping) and was.get("sha256") == named:
                if was.get("body") is not None or body is None:
                    return True
            elif source not in held and len(held) >= RESULTS_KEPT:
                return False
            conn.execute(
                "UPDATE sortyard.job_log SET results = results || jsonb_build_object(%s::text,"
                f" jsonb_build_object('sha256', %s::text, 'body', %s::text)) WHERE {_KEY}",
                (source, named, body, *key),
            )
            return True

    def printed(
        self, tenant: str, item: str, dispatch: int, container: str, prefix: str
    ) -> list[str]:
        """The texts of the dispatch's kept lines of `container` that start with `prefix`, in
        the order kept (a dispatch kept before 0056 keeps its full-result lines only there)."""
        with self._connect() as conn:
            if not logs_ready(conn):
                return []
            rows = conn.execute(
                "SELECT text FROM sortyard.job_log_line"
                f" WHERE {_KEY} AND container = %s AND starts_with(text, %s) ORDER BY seq",
                (tenant, item, dispatch, container, prefix),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def kept_result(self, tenant: str, item: str, dispatch: int, source: str) -> str | None:
        """The sha256 the pod `source` (`job/pod`) named, as kept (`keep_result`); None: not
        kept yet."""
        with self._connect() as conn:
            if not logs_ready(conn) or not results_ready(conn):
                return None
            row = conn.execute(
                f"SELECT results -> %s FROM sortyard.job_log WHERE {_KEY}",
                (source, tenant, item, dispatch),
            ).fetchone()
        said = row[0] if row is not None else None
        return str(said["sha256"]) if isinstance(said, Mapping) and "sha256" in said else None

    def result(
        self, tenant: str, item: str, dispatch: int, job: str, digest: str
    ) -> tuple[bool, str | None]:
        """The whole result kept apart for the Job `job` of the dispatch (`keep_result`) whose
        sha256 is `digest`, from a pod of that Job whose own termination message named it,
        verified again as it is read; None when none is (never part of one), or when any pod of
        the Job that named it was kept as printing no line that matches it (`unavailable`: that
        pod's answer, which no sibling's body overrides, R9). First: whether
        anything was kept for the Job at all (a Job collected before 0056 has nothing)."""
        with self._connect() as conn:
            if not logs_ready(conn) or not results_ready(conn):
                return False, None
            row = conn.execute(
                f"SELECT results FROM sortyard.job_log WHERE {_KEY}", (tenant, item, dispatch)
            ).fetchone()
        held = row[0] if row is not None and isinstance(row[0], Mapping) else {}
        mine = [said for source, said in held.items() if source.startswith(f"{job}/")]
        named = [s for s in mine if isinstance(s, Mapping) and s.get("sha256") == digest]
        # A pod that named this digest and was kept as printing no line that matches it is
        # that pod's answer (a person decides, R9): a sibling pod's body never stands for it.
        if any(said.get("body") is None for said in named):
            return bool(mine), None
        for said in named:
            body = said.get("body")
            if isinstance(body, str) and hashlib.sha256(body.encode()).hexdigest() == digest:
                return True, body
        return bool(mine), None

    def unavailable(self, tenant: str, item: str, dispatch: int, job: str, digest: str) -> bool:
        """Whether a pod of the Job `job` whose own termination message named `digest` was
        kept as printing no line that matches it (`keep_result` with no body): that pod's
        answer, which no line kept in the dispatch's log (whose lines say no pod) overrides."""
        with self._connect() as conn:
            if not logs_ready(conn) or not results_ready(conn):
                return False
            row = conn.execute(
                f"SELECT results FROM sortyard.job_log WHERE {_KEY}", (tenant, item, dispatch)
            ).fetchone()
        held = row[0] if row is not None and isinstance(row[0], Mapping) else {}
        return any(
            source.startswith(f"{job}/")
            and isinstance(said, Mapping)
            and said.get("sha256") == digest
            and said.get("body") is None
            for source, said in held.items()
        )

    def note(self, tenant: str, item: str, dispatch: int, text: str) -> bool:
        """Keep one line the kernel itself writes (container `LOG_SELF`, text already masked)
        on the dispatch's log, after what its Jobs printed: what a person reading the item's
        log needs from the result (a design review's objection, SY-DEC-046). Once: the same
        line again keeps nothing. Kept whatever the Jobs printed: a log cut at the cap still
        keeps it (after its marker), bounded by itself to `NOTE_CAP` bytes, so what the
        workflow acts on is readable however much the Jobs printed. Whether it was kept."""
        text = text.encode()[:NOTE_CAP].decode(errors="ignore")
        key = (tenant, item, dispatch)
        with self._connect() as conn:
            if not logs_ready(conn):
                return False
            _open_log(conn, *key)
            row = conn.execute(
                f"SELECT lines, bytes FROM sortyard.job_log WHERE {_KEY} FOR UPDATE",
                key,
            ).fetchone()
            assert row is not None
            count, size = row
            said = conn.execute(
                f"SELECT 1 FROM sortyard.job_log_line WHERE {_KEY} AND container = %s"
                " AND text = %s",
                (*key, LOG_SELF, text),
            ).fetchone()
            if said is not None:
                return False
            conn.execute(
                "INSERT INTO sortyard.job_log_line"
                " (workspace_id, item_id, dispatch, seq, container, at, text)"
                " VALUES (%s, %s, %s, %s, %s, now(), %s)",
                (*key, count + 1, LOG_SELF, text),
            )
            conn.execute(
                f"UPDATE sortyard.job_log SET lines = %s, bytes = %s WHERE {_KEY}",
                (count + 1, size + len(text.encode()), *key),
            )
            return True

    def drained(self, tenant: str, item: str, dispatch: int, job: str) -> None:
        """The Job had ended and its log was read to its end."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE sortyard.job_log SET drained = array_append(drained, %s)"
                f" WHERE {_KEY} AND NOT %s = ANY(drained)",
                (job, tenant, item, dispatch, job),
            )

    def end(self, tenant: str, item: str, dispatch: int, *, incomplete: bool) -> None:
        """The dispatch's log ends: whole, or `incomplete` when its source was gone first."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE sortyard.job_log SET complete_at = now(), incomplete = %s"
                f" WHERE {_KEY} AND complete_at IS NULL",
                (incomplete, tenant, item, dispatch),
            )

    def collected(self, tenant: str, item: str, dispatch: int, job: str) -> bool:
        """Whether the kept log is positive evidence that the Job `job` was collected whole
        already: the dispatch's log ended complete (`complete_at` set, not `incomplete`: its
        source was never gone before it was read to its end) and this Job is among the ones read
        to their end after they ended (`drained`). Read from the log row, which only the kernel's
        collector writes (never a worker's agent): what a sweep asks of a Job a current kernel's
        collection logic reads as never-final (made before its pods were held until collected, its
        pod garbage-collected since), so such a Job is deleted only on the earlier kernel's own
        proof that nothing of it is lost (R4), never on its absence. False before 0026 (no log is
        kept) and whenever the proof is not there: the Job is kept, never deleted."""
        with self._connect() as conn:
            if not logs_ready(conn):
                return False
            row = conn.execute(
                "SELECT complete_at IS NOT NULL AND NOT incomplete AND %s = ANY(drained)"
                f" FROM sortyard.job_log WHERE {_KEY}",
                (job, tenant, item, dispatch),
            ).fetchone()
        return bool(row and row[0])


def log_dispatch(conn: Conn, tenant: str, item: str) -> int | None:
    """The dispatch whose log a read of the item names by default: its open worker stay's (a
    Job's log from before its first line), else its latest dispatch that has a log; None when
    there is neither (or before 0026)."""
    if not logs_ready(conn):
        return None
    row = conn.execute(
        "SELECT CASE WHEN r.owner = ANY(%s) AND r.left_at IS NULL THEN r.dispatch END,"
        "       (SELECT max(dispatch) FROM sortyard.job_log AS l"
        "         WHERE (l.workspace_id, l.item_id) = (i.workspace_id, i.id))"
        " FROM sortyard.item AS i LEFT JOIN sortyard.item_run AS r"
        "   ON (r.workspace_id, r.item_id, r.sequence) = (i.workspace_id, i.id, i.sequence)"
        " WHERE i.workspace_id = %s AND i.id = %s",
        (list(WORKER_OWNERS), tenant, item),
    ).fetchone()
    if row is None:
        return None
    found = row[0] if row[0] is not None else row[1]
    return None if found is None else int(found)


def stay_log(conn: Conn, tenant: str, item: str, state: str) -> int | None:
    """The dispatch of the item's latest stay in `state` before its current one, when that
    dispatch has a log; else None: what a stop that came from `state` links to."""
    if not logs_ready(conn):
        return None
    row = conn.execute(
        "SELECT r.dispatch FROM sortyard.item AS i JOIN sortyard.item_run AS r"
        "   ON (r.workspace_id, r.item_id) = (i.workspace_id, i.id) AND r.sequence < i.sequence"
        " JOIN sortyard.job_log AS l"
        "   ON (l.workspace_id, l.item_id, l.dispatch) = (r.workspace_id, r.item_id, r.dispatch)"
        " WHERE i.workspace_id = %s AND i.id = %s AND r.state = %s"
        " ORDER BY r.sequence DESC LIMIT 1",
        (tenant, item, state),
    ).fetchone()
    return None if row is None else int(row[0])


@dataclass(frozen=True)
class LogRead:
    """One read of a dispatch's log: its lines after a line, and whether that reaches its end
    once it ended (`complete`), or once it ended with its source gone first (`incomplete`)."""

    lines: list[dict[str, Any]]
    complete: bool
    incomplete: bool
    #: The item's trace (I123, traces), as the log row keeps it; None before 0027 or no row.
    trace_id: str | None = None


def read_log(
    conn: Conn, tenant: str, item: str, dispatch: int, after: int = 0, limit: int = LOG_PAGE
) -> LogRead:
    """The dispatch's lines after the line `after`, at most `limit`, each `{seq, container, at,
    text}`. Nothing before 0026."""
    if not logs_ready(conn):
        return LogRead([], False, False)
    with conn.cursor(row_factory=dict_row) as cursor:
        lines = cursor.execute(
            "SELECT seq, container, at, text FROM sortyard.job_log_line"
            f" WHERE {_KEY} AND seq > %s ORDER BY seq LIMIT %s",
            (tenant, item, dispatch, after, limit),
        ).fetchall()
    trace = "trace_id" if traces_ready(conn) else "NULL"
    row = conn.execute(
        f"SELECT lines, complete_at IS NOT NULL, incomplete, {trace} FROM sortyard.job_log"
        f" WHERE {_KEY}",
        (tenant, item, dispatch),
    ).fetchone()
    if row is None:
        return LogRead(lines, False, False)
    reached = row[1] and (lines[-1]["seq"] if lines else after) >= row[0]
    return LogRead(lines, bool(reached and not row[2]), bool(reached and row[2]), row[3])
