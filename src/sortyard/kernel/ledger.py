"""The kernel's projection in Postgres: items, runs, links and the event ledger.

(company/HARNESS-V3.md section 3.2, SY-V3-LEDGER-AND-VIEW.) The item workflow owns item state.
`Ledger.record` is the workflow's record step: for every transition it writes the item row, the
run rows and one ledger Event in a single database call (`sortyard.record_item_transition`,
migration 0003), so they land together or not at all. The tracker view (`queue`, `timeline`)
reads this projection and nothing else. Nothing here, and no endpoint, writes item state any
other way; the database refuses a direct update.

The tenant identifier is `workspace_id`, on every row.

Each Event also says which harness.lifecycle.v1 kind it is (`lifecycle_kind`), so the measure
job that scores the legacy conductor can score this kernel from the same kinds.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard.kernel import asks
from sortyard.kernel.item import Payload
from sortyard.kernel.states import merged_states
from sortyard.kernel.store import OPEN_KINDS, Conn, merged_of, pins_ready

LIFECYCLE_RECORD_TYPE = "harness.lifecycle.v1"
#: The kinds of harness.lifecycle.v1 (k3s-harness control-plane/conductor/lifecycle_events.py).
LIFECYCLE_KINDS = frozenset(
    {"released", "merged", "handback", "readiness_hold", "readiness_cleared", "refused"}
    | {"main_red", "main_green", "coverage", "completion", "release_suspended"}
    | {"tunable_default", "secret_repaired", "capacity_step"}
)
ACTOR = {"kind": "system", "id": "item-workflow"}
#: What an Event of a stage run's transition records of the run (SY-DEC-028 (4).1).
RUN_PARTIES = ("on_behalf_of", "acting_identity_id", "run_id")
_APPEND_ONCE = "INSERT INTO sortyard.event (doc) VALUES (%s) ON CONFLICT (id) DO NOTHING"


class LinkRefused(ValueError):
    """The link would make an item wait on itself, directly or through other items."""


def lifecycle_kind(transition: Mapping[str, Any]) -> str | None:
    """The harness.lifecycle.v1 kind of a transition.

    - into a state the table marks with a lifecycle kind (`lifecycle = "merged"` on the
      shipped table's merged state): that kind. A terminal state the table does not mark,
      such as a cancelled one added later, is not counted as merged.
    - into a decision because the work came back without finishing (an outcome, a passed
      limit): `handback`. A person's request is put to the decision too, and is not a handback.
    - into a wait on a named need: `readiness_hold`; out of one, back to work:
      `readiness_cleared`. A wait that ends at its limit goes to a decision (`handback`); no
      `readiness_cleared` is written for it, because nothing cleared.
    - out of the queue into work: `released`

    harness.lifecycle.v1 has no kind for a move between two work states (building to checking,
    say), for entering the queue, or for a decision's answer. Those return None: the ledger
    keeps the Event, and it has no lifecycle kind to be scored under. `completion` (verified or
    reported-only) is never returned: the kernel has no verifier yet.
    """
    entered, left = transition.get("state_kind"), transition.get("from_kind")
    declared = transition.get("lifecycle")
    if isinstance(declared, str):
        return declared
    if entered == "decision":
        return None if transition.get("cause") == "request" else "handback"
    if entered == "need":
        return "readiness_hold"
    if left == "need" and entered == "work":
        return "readiness_cleared"
    if left == "queue" and entered == "work":
        return "released"
    return None


def _digest(tenant: str, item: str) -> str:
    """One item of one tenant, as 32 hex characters."""
    return hashlib.sha256(f"{len(tenant)}:{tenant}{item}".encode()).hexdigest()[:32]


def _timestamp(value: str) -> str:
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError(f"a transition's entered_at carries its offset: {value!r}")
    return moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


# The facts of a transition that an Event carries as given, and as null when not given.
_WHEN_GIVEN = ("owner", "limit", "outcome", "default", "action", "decision", "request")


def _fix_diff(detail: Any) -> dict[str, Any]:
    record = detail.get("fix_diff") if isinstance(detail, Mapping) else None
    if not isinstance(record, Mapping):
        return {}
    places = {
        k: [n for n in record.get(k) or [] if type(n) is int]
        for k in ("answered", "unanswered", "unknown")
        if k != "unknown" or k in record
    }
    earlier = record.get("earlier")
    return {"fix_diff": {"earlier": earlier if type(earlier) is int else None, **places}}


def _ended(transition: Mapping[str, Any]) -> dict[str, Any]:
    """For a stay an owner's @ended reply ended, the reason it gave (`ended`), as a fact.

    Only from a transition whose stay detail carries the same reason as its move: the item
    workflow records both from this release on. A transition recorded before (its move has
    `ended`, its detail none) gives the Event it gave then, so a record step that committed on
    an earlier release and is retried on this one appends the same Event again, never one of
    the same id with other facts, which the ledger refuses."""
    reason, detail = transition.get("ended"), transition.get("detail")
    if reason is None or not isinstance(detail, Mapping) or detail.get("ended") != reason:
        return {}
    return {"ended": reason}


def event_for(
    transition: Mapping[str, Any], run: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The ledger Event (spec/event.schema.json, less the seq the ledger assigns) of a transition.

    With ``run`` (a transition a service account makes on a stage run: its ``actor``, and the
    run's ``on_behalf_of``, ``acting_identity_id`` and ``run_id``), the Event names those;
    without, the item workflow is its actor, as before.

    It carries the state left, the state entered, the owner, the limit and the typed reason,
    and for an item that ended without merging what it left (`left_open`, as its row has it).
    Its id is fixed by the tenant, the item and the transition's sequence, so recording a
    transition twice appends one Event. The tenant and the item go into the id as a digest: both
    may contain every character an id allows, so no separator could keep two tenants' ids apart.
    """
    tenant, item, sequence = transition["tenant"], transition["item"], transition["sequence"]
    facts = {
        "sequence": sequence,
        "reason": transition["reason"],
        "cause": transition["cause"],
        **{key: transition.get(key) for key in _WHEN_GIVEN},
        **{key: transition[key] for key in ("left_open",) if key in transition},
        **_ended(transition),
        # What a review of a fix's diff recorded of the findings sent to the fix (rule
        # fix-diff-review): the places of those answered and unanswered, numbers only.
        # Only on the transition out of the review that made it (a retry of the next stay
        # carries the same detail, and records nothing again).
        **(
            _fix_diff(transition.get("detail"))
            if transition.get("from_state") == "reviewing"
            else {}
        ),
        "lifecycle": {"record_type": LIFECYCLE_RECORD_TYPE, "kind": lifecycle_kind(transition)},
    }
    return {
        "id": f"item-{_digest(tenant, item)}-{sequence}",
        "workspace_id": tenant,
        "ts": _timestamp(transition["entered_at"]),
        "actor": dict(run["actor"]) if run else ACTOR,
        **({key: run[key] for key in RUN_PARTIES} if run else {}),
        "object": {"kind": "item", "id": item},
        "transition": {
            "name": transition["cause"],
            "from": transition.get("from_state"),
            "to": transition["state"],
        },
        "facts": facts,
        "refs": [f"audit-log:{audit_id(tenant, item, sequence)}"] if run else [],
    }


def audit_id(tenant: str, item: str, sequence: Any) -> str:
    """The id of the AuditLog entry of a transition taken on a stage run: fixed by the
    transition, as its Event's is, so recording it twice writes one."""
    return f"audit-item-{_digest(tenant, item)}-{sequence}"


def audit_for(transition: Mapping[str, Any], run: Mapping[str, Any]) -> dict[str, Any]:
    """The AuditLog entry (spec/audit-log.schema.json) of a transition the item workflow takes
    on a stage run on its own (an automatic one: review after build, say): an update of the
    item by its actor on behalf of the principal the run is bound to, with the run's acting
    identity and id, from the run's own stored binding (SY-DEC-028 (4).1)."""
    tenant, item, sequence = transition["tenant"], transition["item"], transition["sequence"]
    return {
        "id": audit_id(tenant, item, sequence),
        "workspace_id": tenant,
        "ts": _timestamp(transition["entered_at"]),
        "actor": dict(run["actor"]),
        **{key: run[key] for key in RUN_PARTIES},
        "channel": "system",
        "action": "update",
        "object": {"kind": "item", "id": item},
        "before": {"state": transition.get("from_state")},
        "after": {
            "state": transition["state"],
            "cause": transition["cause"],
            "sequence": sequence,
        },
    }


class Ledger:
    """Writes to the projection. `connect` opens a connection; each call is one transaction."""

    def __init__(
        self,
        connect: Callable[[], Conn],
        closing: Callable[[str, str, int], None] | None = None,
    ) -> None:
        """``closing(tenant, item, dispatch)``: what a stay's close writes outside PostgreSQL
        before it commits (`KubeJobs.close_stay`: each of its Jobs marked, so none is published
        after). When it raises, the transition is not recorded: the stay stays open and the
        workflow's record step is retried under its backoff."""
        self._connect = connect
        self._closing = closing

    def create_item(
        self,
        *,
        tenant: str,
        item: str,
        project: str,
        title: str,
        risk_tier: str = "medium",
        milestone: str | None = None,
    ) -> None:
        """Add an item. It has no state until its workflow records the first transition."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sortyard.item"
                " (workspace_id, id, project_id, milestone_id, title, risk_tier)"
                " VALUES (%s, %s, %s, %s, %s, %s)",
                (tenant, item, project, milestone, title, risk_tier),
            )

    def link(self, *, tenant: str, item: str, blocked_by: str) -> None:
        """Record that `item` is blocked by `blocked_by`. A link that closes a cycle is refused."""
        with self._connect() as conn:
            # One writer of links per tenant at a time, so two links cannot close a cycle
            # between them.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"item_link:{tenant}",))
            cycle = conn.execute(
                "WITH RECURSIVE upstream (id) AS ("
                "    SELECT %(blocked_by)s::text"
                "    UNION"
                "    SELECT l.blocked_by FROM sortyard.item_link AS l"
                "    JOIN upstream AS u ON l.item_id = u.id"
                "    WHERE l.workspace_id = %(tenant)s"
                ") SELECT 1 FROM upstream WHERE id = %(item)s",
                {"tenant": tenant, "item": item, "blocked_by": blocked_by},
            ).fetchone()
            if cycle is not None:
                raise LinkRefused(
                    f"{item} cannot be blocked by {blocked_by}: it would wait on itself"
                )
            conn.execute(
                "INSERT INTO sortyard.item_link (workspace_id, item_id, blocked_by)"
                " VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (tenant, item, blocked_by),
            )

    def record(
        self,
        transition: Mapping[str, Any],
        run: Mapping[str, Any] | None = None,
        then: Callable[[Conn], None] | None = None,
    ) -> None:
        """The item workflow's record step: the item row, its runs and its Event, together.
        ``run``: the stage run the transition is an action on (`event_for`). ``then``: what
        else entering the stay writes, in the same transaction, only when this call records
        it: a retry of a transition already recorded (or one older than the item's latest)
        writes nothing more (sy-escalated-slot-grace: the grant a stay keeps or gives back)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT sequence FROM sortyard.item WHERE (workspace_id, id) = (%s, %s) FOR UPDATE",
                (transition.get("tenant"), transition.get("item")),
            ).fetchone()
            fresh = row is not None and int(transition["sequence"]) > int(row[0] or 0)
            tenant, item = transition.get("tenant"), transition.get("item")
            held = _open_dispatch(conn, tenant, item) if fresh and self._closing else None
            conn.execute(
                "SELECT sortyard.record_item_transition(%s, %s)",
                (Jsonb(dict(transition)), Jsonb(event_for(transition, run))),
            )
            if held is not None and _open_dispatch(conn, tenant, item) != held:
                # This transition closes the stay of `held` (the item's row locked FOR UPDATE:
                # no launch holds it now). Kubernetes first: every Job of that stay is marked
                # before the close commits, or it does not commit (the stay stays open).
                assert self._closing is not None
                self._closing(str(tenant), str(item), held)
            if then is not None and fresh:
                then(conn)
            if run:  # its AuditLog entry, in the same transaction, once
                conn.execute(
                    "INSERT INTO sortyard.audit_log (doc) VALUES (%s) ON CONFLICT (id) DO NOTHING",
                    [Jsonb(audit_for(transition, run))],
                )

    def escalate(self, transition: Payload, facts: Payload, episode: str | None = None) -> None:
        """An escalation Event after a recorded transition's, dated as it: appended once, or
        once for the tenant's `episode` when one is named, whichever item records it first.

        Its facts name who is asked first (`asked`, SY-DEC-028's operator) and the items of its
        project that wait on it, transitively (`held`, their count, and `held_ids`), read as it is
        appended (SY-DEC-040, P4); the open asks list reads them again, as they are now."""
        event = event_for(transition)
        moved = {"name": "escalation", "from": transition["state"], "to": transition["state"]}
        once = f"escalation-{_digest(transition['tenant'], episode)}" if episode else None
        event |= {"id": once or f"{event['id']}-escalation", "transition": moved}
        with self._connect() as conn:
            behind = asks.held(conn, str(transition["tenant"]), str(transition["item"]))
            ask = {"asked": list(asks.ROUTE[:1]), "held": len(behind), "held_ids": behind}
            event["facts"] = {**ask, **dict(facts)}
            conn.execute(_APPEND_ONCE, [Jsonb(event)])


def _open_dispatch(conn: Conn, tenant: Any, item: Any) -> int | None:
    """The dispatch of the item's open stay (as `store.Hold` reads it), or None: none open."""
    row = conn.execute(
        "SELECT r.dispatch FROM sortyard.item AS i JOIN sortyard.item_run AS r"
        "   ON (r.workspace_id, r.item_id, r.sequence) = (i.workspace_id, i.id, i.sequence)"
        " WHERE i.workspace_id = %s AND i.id = %s AND i.state_kind = ANY(%s)",
        (tenant, item, list(OPEN_KINDS)),
    ).fetchone()
    return None if row is None or row[0] is None else int(row[0])


# The columns of an item that the queue gives as they are stored.
_AS_STORED = ("id", "title", "milestone_id", "risk_tier", "state", "owner")


def queue(
    conn: Conn, tenant: str, project: str, now: datetime | None = None
) -> list[dict[str, Any]]:
    """A project's items that are not done, in link order, each with its state, owner and age.

    Link order: an item comes after every item it is blocked by. Items that no link orders
    keep the order they were created in; a milestone groups items and never orders them. Age
    is the time since the item entered its state (since it was created, for one not started).
    A blocker that ended without merging (withdrawn) still blocks, named in `ended_blockers`.
    """
    with conn.cursor(row_factory=dict_row) as cursor:
        if now is None:
            now = cursor.execute("SELECT now() AS now").fetchone()["now"]  # type: ignore[index]
        rows = cursor.execute(
            "SELECT id, title, milestone_id, risk_tier, state, owner, limit_text, reason,"
            "       entered_at, created_at"
            " FROM sortyard.item"
            " WHERE workspace_id = %s AND project_id = %s"
            "   AND state_kind IS DISTINCT FROM 'terminal'"
            " ORDER BY position",
            (tenant, project),
        ).fetchall()
        links = cursor.execute(
            "SELECT l.item_id, l.blocked_by, b.state AS ended FROM sortyard.item_link AS l"
            " JOIN sortyard.item AS i ON i.workspace_id = l.workspace_id AND i.id = l.item_id"
            " LEFT JOIN sortyard.item_spec AS bs"
            "   ON (bs.workspace_id, bs.item_id) = (l.workspace_id, l.blocked_by)"
            " LEFT JOIN sortyard.item AS b ON (b.workspace_id, b.id) = (l.workspace_id,"
            "   l.blocked_by) AND b.state_kind = 'terminal'"
            f"   AND NOT b.state = ANY({merged_of('bs', pins_ready(conn))})"
            " WHERE l.workspace_id = %s AND i.project_id = %s",
            (merged_states(), tenant, project),
        ).fetchall()
    waiting_on: dict[str, set[str]] = {row["id"]: set() for row in rows}
    ended: dict[str, dict[str, str]] = {row["id"]: {} for row in rows}
    for link in links:
        # A blocker that is merged, or in another project, no longer holds anything back here.
        if link["item_id"] in waiting_on and link["blocked_by"] in waiting_on:
            waiting_on[link["item_id"]].add(link["blocked_by"])
        elif link["item_id"] in ended and link["ended"]:
            ended[link["item_id"]][link["blocked_by"]] = link["ended"]
    ordered: list[dict[str, Any]] = []
    placed: set[str] = set()
    remaining = list(rows)
    while remaining:
        ready = [row for row in remaining if waiting_on[row["id"]] <= placed]
        # Links cannot form a cycle (Ledger.link refuses one); if rows written some other way
        # do, list what is left in creation order instead of hiding it.
        for row in ready or remaining:
            since = row["entered_at"] or row["created_at"]
            ordered.append(
                {
                    **{key: row[key] for key in _AS_STORED},
                    "limit": row["limit_text"],
                    "reason": row["reason"],
                    "entered_at": row["entered_at"].isoformat() if row["entered_at"] else None,
                    "age_seconds": max(0, int((now - since).total_seconds())),
                    "blocked_by": sorted(waiting_on[row["id"]] | set(ended[row["id"]])),
                    "ended_blockers": ended[row["id"]],
                }
            )
            placed.add(row["id"])
        remaining = [row for row in remaining if row["id"] not in placed]
    return ordered


def timeline(conn: Conn, tenant: str, item: str) -> list[dict[str, Any]] | None:
    """One item's Events in ledger order, or None when the tenant has no such item."""
    known = conn.execute(
        "SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s", (tenant, item)
    ).fetchone()
    if known is None:
        return None
    rows = conn.execute(
        "SELECT doc FROM sortyard.event"
        " WHERE workspace_id = %s AND object_kind = 'item' AND object_id = %s ORDER BY seq",
        (tenant, item),
    ).fetchall()
    return [row[0] for row in rows]
