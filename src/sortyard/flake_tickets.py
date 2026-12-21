"""The flake registry's production wiring (sy-flake-auto-recheck): which tests are known flakes
of an item's scope, and the fix ticket filed for a test quarantined at its second strike.

A test is a known flake of a scope only where the flake-signatures definition that applies to
the scope's project (the project's latest, else the workspace's: `definitions.resolve`, the
operator API's own registry) names it with an output pattern found in what it failed with
(`sortyard.flakes.match`: never on a test id alone). The fix entry is filed as an open backlog
entry of that project, in the strike's own transaction, under an id of the scope and test: a
retried strike finds it filed and files no second one.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

from psycopg.types.json import Jsonb

from sortyard import definitions, flakes
from sortyard.api import handlers, store
from sortyard.kernel.flake_registry import FlakeScope
from sortyard.kernel.store import Conn, Connect

#: Who files a flake's fix entry, on its AuditLog entry and ledger Event.
ACTOR = {"kind": "system", "id": "flake-registry"}
#: The rank step below the project's bottom open entry (the findings filer's).
RANK_STEP = 1024.0


def registered(connect: Connect) -> Callable[[FlakeScope, str, str], bool]:
    """Whether `test`, failing with `output`, is a known flake of `scope`: its project's
    flake-signatures definition has a signature of it whose pattern the output matches."""

    def known(scope: FlakeScope, test: str, output: str) -> bool:
        with connect() as conn:
            found = definitions.resolve(
                conn, scope.workspace, definitions.FLAKE_SIGNATURES, scope.project or None
            )
        return flakes.match(found.record or {}, test, output) is not None

    return known


def entry_id(scope: FlakeScope, test: str) -> str:
    """The fix entry's backlog id: one per scope and test, so a retry files none again."""
    digest = hashlib.sha256(json.dumps([*scope.key, test]).encode()).hexdigest()[:16]
    return f"flake-fix-{digest}"


def file_fix(conn: Conn, scope: FlakeScope, entry: Mapping[str, Any]) -> str | None:
    """File `entry` (a quarantined test's fix entry) as an open backlog entry of the scope's
    project, in the caller's transaction; its id, or None for an item with no project to file
    it in (the entry is kept in the registry's flake_fix either way)."""
    if not scope.project:
        return None
    oid = entry_id(scope, str(entry["test"]))
    handlers.claim_id(conn, scope.workspace, oid)
    if conn.execute(
        "SELECT 1 FROM sortyard.backlog_entry WHERE workspace_id = %s AND id = %s"
        " UNION ALL SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s",
        (scope.workspace, oid, scope.workspace, oid),
    ).fetchone():
        return oid  # filed before (a retried strike): one ticket per test
    where = conn.execute(
        "SELECT lane, base FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
        (scope.workspace, scope.item),
    ).fetchone()
    lane, base = where if where is not None else (None, None)
    test = str(entry["test"])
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
        return oid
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
