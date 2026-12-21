"""The flake registry's production wiring (sy-flake-auto-recheck): which tests are known flakes
of an item's scope, and the fix ticket filed for a test quarantined at its second strike.

A test is a known flake of a scope only where the flake-signatures definition that applies to
the scope's project (the project's latest, else the workspace's: `definitions.resolve`, the
operator API's own registry) names it, for the scope's repository, with an output pattern found
in what it failed with (`sortyard.flakes.match_bounded`: never on a test id alone, and with an
execution bound). The fix entry is filed as an open backlog entry of that project, in the
strike's own transaction, under an id derived from its immutable facts (`entry_id`: the filer,
the scope and the test): a retried strike finds the entry this filer made under that id (by its
create Event's actor, never by an editable backlog field) and files no second one. admitItem
never takes that id for an item (`handlers.not_a_filed_reference`).
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable, Mapping
from typing import Any

from psycopg.types.json import Jsonb

from sortyard import definitions, flakes
from sortyard.api import handlers, store
from sortyard.kernel.flake_registry import FlakeScope, left
from sortyard.kernel.store import Conn, Connect

#: Who files a flake's fix entry, on its AuditLog entry and ledger Event.
ACTOR = handlers.FLAKE_FILER
#: The rank step below the project's bottom open entry (the findings filer's).
RANK_STEP = 1024.0


def registered(connect: Connect) -> Callable[[FlakeScope, str, str, float], bool]:
    """Whether `test`, failing with `output`, is a known flake of `scope`: its project's
    flake-signatures definition has a signature of it, naming the scope's repository, whose
    pattern the output matches. A signature of another repository of the project, or of none,
    registers nothing here. The operator's pattern runs with an execution bound
    (`flakes.match_bounded`) of the time left before `until`, the observation's one shared match
    deadline (`sortyard.kernel.flake_registry.MATCH_SECONDS` for all its checks and tests): one
    that does not finish in time, or a test reached after the deadline, is no match, and the
    failure is red and goes to a person as before."""

    def known(scope: FlakeScope, test: str, output: str, until: float) -> bool:
        if not scope.repository or not left(until):
            return False
        with connect() as conn:
            found = definitions.resolve(
                conn, scope.workspace, definitions.FLAKE_SIGNATURES, scope.project or None
            )
        seconds = left(until)
        if not seconds:
            return False
        matched = flakes.match_bounded(
            found.record or {}, test, output, repository=scope.repository, seconds=seconds
        )
        return matched is not None

    return known


def entry_id(scope: FlakeScope, test: str) -> str:
    """The fix ticket's backlog id: a hash of its immutable facts, the filer (`ACTOR`) and the
    scope's project and repository and the test (the workspace is the id's own namespace). The
    ticket is found again by this id alone (`file_fix`), never by a backlog field an edit can
    change, so an entry edited to name another test never stands for that test."""
    facts = [ACTOR["kind"], ACTOR["id"], scope.project, scope.repository, test]
    digest = hashlib.sha256(json.dumps(facts).encode()).hexdigest()[:24]
    return f"flake-fix-{digest}"


# Whether the backlog entry `id` is one this filer created (its create Event's actor is ACTOR).
# Its id is `entry_id` of its scope and test: being this filer's under that id is the whole of
# what makes it that test's ticket, whatever its editable fields now say.
_FILED = (
    "SELECT 1 FROM sortyard.backlog_entry AS b"
    " JOIN sortyard.event AS e ON e.workspace_id = b.workspace_id"
    "   AND e.object_kind = 'backlog_entry' AND e.object_id = b.id AND e.transition = 'create'"
    "   AND e.doc->'actor' = %s"
    " WHERE b.workspace_id = %s AND b.id = %s LIMIT 1"
)


def file_fix(conn: Conn, scope: FlakeScope, entry: Mapping[str, Any]) -> str | None:
    """File `entry` (a quarantined test's fix entry) as an open backlog entry of the scope's
    project, in the caller's transaction; its id, or None for an item with no project to file
    it in (the entry is kept in the registry's flake_fix either way)."""
    if not scope.project:
        return None
    test = str(entry["test"])
    oid = entry_id(scope, test)
    # Claimed before it is checked, as admitItem claims it (`handlers.not_a_filed_reference`,
    # which never admits an item under an id this filer filed).
    handlers.claim_id(conn, scope.workspace, oid)
    if conn.execute(_FILED, (Jsonb(ACTOR), scope.workspace, oid)).fetchone() is not None:
        return oid  # filed before (a retried strike): one ticket per test
    if _taken(conn, scope.workspace, oid):
        # Another row (any item or entry, of any project) holds the id: it is not this
        # ticket, so the ticket takes a fresh id of its own.
        oid = f"{oid}-{secrets.token_hex(4)}"
        handlers.claim_id(conn, scope.workspace, oid)
        if _taken(conn, scope.workspace, oid):
            raise RuntimeError(f"flake fix entry id {oid} is taken")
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
    if row is None:
        raise RuntimeError(f"flake fix entry id {oid} is taken")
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
    return oid


def _taken(conn: Conn, workspace: str, oid: str) -> bool:
    """Whether any backlog entry or item of the workspace holds the id `oid`."""
    return (
        conn.execute(
            "SELECT 1 FROM sortyard.backlog_entry WHERE workspace_id = %s AND id = %s"
            " UNION ALL SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s",
            (workspace, oid, workspace, oid),
        ).fetchone()
        is not None
    )
