"""The flake registry's production wiring (sy-flake-auto-recheck): which tests are known flakes
of an item's scope, and the fix ticket filed for a test quarantined at its second strike.

A test is a known flake of a scope only where the flake-signatures definition that applies to
the scope's project (the project's latest, else the workspace's: `definitions.resolve`, the
operator API's own registry) names that exact test id for the scope's repository: set
membership, never a regular expression over the check's output, so nothing here needs a match
deadline or a statement budget (lead, 2026-12-21, decided a).

The fix entry is filed as an open backlog entry of that project, in the strike's own
transaction, under the id `flake_registry.ticket_id` (`flake-fix-` and 12 hex characters of
sha256(repository + test id)). Only this filer names anything under that prefix: admission and
backlog creation refuse it to everyone else (`handlers.not_a_flake_ticket`), so no other project
can reserve or exhaust it. Filing is idempotent on the id: where this filer's ticket already
exists, filing records the strike against it and never raises (decided b). A row under the id
that this filer did not create (one an earlier release admitted before the prefix was
reserved) is left untouched and never linked: the ticket takes the next suffix, `<id>-2`,
`<id>-3` and so on.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from psycopg.types.json import Jsonb

from sortyard import definitions
from sortyard.api import handlers, store
from sortyard.kernel import admission
from sortyard.kernel.flake_registry import FlakeScope, named, ticket_id
from sortyard.kernel.store import Conn, Connect

#: Who files a flake's fix entry, on its AuditLog entry and ledger Event.
ACTOR = handlers.FLAKE_FILER
#: The rank step below the project's bottom open entry (the findings filer's).
RANK_STEP = 1024.0


def registered(connect: Connect) -> Callable[[FlakeScope, str], bool]:
    """Whether `test` is a known flake of `scope`: its project's flake-signatures definition
    has a signature whose test is exactly `test` and whose repository is the scope's. A
    signature of another repository of the project, or of none, registers nothing here."""

    def known(scope: FlakeScope, test: str) -> bool:
        if not scope.repository or not test:
            return False
        with connect() as conn:
            found = definitions.resolve(
                conn, scope.workspace, definitions.FLAKE_SIGNATURES, scope.project or None
            )
        return named(found.record or {}, scope.repository, test)

    return known


def entry_id(scope: FlakeScope, test: str) -> str:
    """The fix ticket's backlog id (`flake_registry.ticket_id` of the scope's repository and
    the test)."""
    return ticket_id(scope.repository, test)


def file_fix(conn: Conn, scope: FlakeScope, entry: Mapping[str, Any]) -> str | None:
    """File `entry` (a quarantined test's fix entry) as an open backlog entry of the scope's
    project, in the caller's transaction; its id, or None for an item with no project to file
    it in (the entry is kept in the registry's flake_fix either way)."""
    if not scope.project:
        return None
    test = str(entry["test"])
    base_id = entry_id(scope, test)
    # The ticket's id is the first of `<id>`, `<id>-2`, `<id>-3` ... that is either this filer's
    # own entry (its provenance: the entry's create event, by `ACTOR`, on the append-only
    # ledger) or held by nothing at all. A row another writer holds under the id (an entry or
    # item an earlier release admitted before the prefix was reserved, its pin or reservation)
    # is never reused, linked or changed: the next suffix is taken. Each id is claimed (as
    # admitItem claims an id) before it is looked at.
    suffix = 1
    while True:
        oid = base_id if suffix == 1 else f"{base_id}-{suffix}"
        suffix += 1
        handlers.claim_id(conn, scope.workspace, oid)
        if _filed_here(conn, scope.workspace, oid):
            # This test's ticket: the strike is recorded against it; nothing raises.
            _struck_again(conn, scope, oid, entry)
            return oid
        if _taken(conn, scope.workspace, oid):
            continue
        if _insert(conn, scope, oid, test, entry):
            return oid


def _filed_here(conn: Conn, tenant: str, oid: str) -> bool:
    """Whether the backlog entry `oid` exists and was created by this filer (`ACTOR`)."""
    return conn.execute(handlers.FILED_ENTRY, (Jsonb(ACTOR), tenant, oid)).fetchone() is not None


def _taken(conn: Conn, tenant: str, oid: str) -> bool:
    """Whether anything holds the id `oid` (`admission.TAKEN`: an item, a backlog entry, an
    admission's pin or another entry's reservation)."""
    row = conn.execute(admission.TAKEN, {"ws": tenant, "id": oid, "entry": oid}).fetchone()
    return bool(row and row[0])


def _insert(conn: Conn, scope: FlakeScope, oid: str, test: str, entry: Mapping[str, Any]) -> bool:
    """File the ticket as the backlog entry `oid`; False when the id was taken meanwhile."""
    where = conn.execute(
        "SELECT lane, base FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
        (scope.workspace, scope.item),
    ).fetchone()
    lane, base = where if where is not None else (None, None)
    path = test.split("::", 1)[0]
    title = str(entry["title"])
    spec = {
        "outcome": (
            f"The flaky test {test} in {scope.repository} passes reliably and is taken out of"
            f" quarantine (quarantined on {entry['filed']} after {entry['strikes']} strikes)."
        ),
        "acceptance": [{"name": f"{test} passes reliably", "test": path}],
        "flake": dict(entry),
    }
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"backlog:{scope.workspace}:{scope.project}",),
    )
    (bottom,) = conn.execute(
        "SELECT max(rank) FROM sortyard.backlog_entry"
        " WHERE workspace_id = %s AND project_id = %s AND state = 'open'",
        (scope.workspace, scope.project),
    ).fetchone() or (None,)
    rank = (bottom or 0.0) + RANK_STEP
    source = f"flake:{scope.item}"
    asked: dict[str, Any] = {
        "project_id": scope.project,
        "source": source,
        "blocked_by": [],
        "title": title,
        "spec": spec,
        "lane": lane,
        "repository": scope.repository,
        "base": base,
        "risk_tier": "medium",
    }
    row = conn.execute(
        "INSERT INTO sortyard.backlog_entry (workspace_id, id, project_id, title, spec, lane,"
        " repository, base, risk_tier, rank, source, created_hash)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT DO NOTHING RETURNING created_at, updated_at",
        (
            scope.workspace,
            oid,
            scope.project,
            title,
            Jsonb(spec),
            lane,
            scope.repository,
            base,
            "medium",
            rank,
            source,
            store.content_hash({"id": oid, **asked}),
        ),
    ).fetchone()
    if row is None:  # taken meanwhile (the claim makes this unreachable): the next suffix
        return False
    after = {
        "id": oid,
        **asked,
        "rank": rank,
        "state": "open",
        "drop_reason": None,
        "created_at": row[0].isoformat(),
        "updated_at": row[1].isoformat(),
    }
    store.record(
        conn,
        scope.workspace,
        ACTOR,
        "backlog_entry",
        oid,
        action="create",
        transition="create",
        before=None,
        after=after,
        facts={"flake": {"test": test, "project_id": scope.project, "item": scope.item}},
        channel="system",
    )
    return True


def _struck_again(conn: Conn, scope: FlakeScope, oid: str, entry: Mapping[str, Any]) -> None:
    """Record, on the existing ticket `oid`'s ledger, the strike that quarantined the test again
    (another project, or the test quarantined anew): the ticket itself is not changed."""
    store.record(
        conn,
        scope.workspace,
        ACTOR,
        "backlog_entry",
        oid,
        action="update",
        transition="flake-strike",
        before=None,
        after=None,
        facts={
            "flake": {
                "test": str(entry["test"]),
                "project_id": scope.project,
                "item": scope.item,
                "strikes": entry.get("strikes"),
                "runs": list(entry.get("runs", ())),
            }
        },
        channel="system",
    )
