"""The flake registry (sy-flake-two-strikes-v2; lead decision 2026-12-21, owner I141: flaky
tests get two strikes, then a fix or quarantine with a ticket the same day; never just rerun).

A table keyed by (project, repository, test id), sortyard.flake_registry (migration 0057). A
test is registered by its exact test id: there are no patterns and no regex, so a failed test
is flaky only when its id is a row's id, character for character.

- `registered`: which of a red check's failed test ids are registered for the item's project
  and repository.
- `strike`: one strike on each, at most once per failed run (`run_key`, the failed runs' ids),
  in one transaction on the rows; at the second strike the row is quarantined.
- `file_tickets`: after that commit, each quarantined row with no ticket gets one fix ticket,
  filed as an ordinary backlog entry with an ordinary generated id. The entry and the row's
  `ticket` are written in one transaction under the row's lock, so a row with a ticket files
  nothing more, a strike seen twice files once, and a filing that failed is retried on the next
  pass (nothing was written).

Before 0057 nothing is registered, so every red is as it was.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterable
from typing import Any

from psycopg.types.json import Jsonb

from sortyard.api import store as api_store

Connect = Callable[[], Any]

#: Who files a quarantined flaky test's fix ticket, on its AuditLog entry and ledger Event.
FLAKE_FILER = {"kind": "system", "id": "flake-registry"}
STRIKES_TO_QUARANTINE = 2
RANK_STEP = 1024.0

_READY = False


def ready(conn: Any) -> bool:
    """Whether the database keeps the flake registry (migration 0057); once seen, kept."""
    global _READY
    if not _READY:
        row = conn.execute("SELECT to_regclass('sortyard.flake_registry') IS NOT NULL").fetchone()
        _READY = bool(row and row[0] is True)
    return _READY


def register(conn: Any, tenant: str, project: str, repository: str, test_id: str) -> bool:
    """Register `test_id` (exact) for the project's `repository`; true when it was not before."""
    if not isinstance(test_id, str) or not test_id.strip():
        raise ValueError("a flaky test is registered by its exact, non-empty test id")
    row = conn.execute(
        "INSERT INTO sortyard.flake_registry (workspace_id, project_id, repository, test_id)"
        " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING test_id",
        (tenant, project, repository, test_id),
    ).fetchone()
    return row is not None


def _project(conn: Any, tenant: str, item: str) -> str | None:
    row = conn.execute(
        "SELECT project_id FROM sortyard.item WHERE workspace_id = %s AND id = %s",
        (tenant, item),
    ).fetchone()
    return None if row is None else str(row[0])


class StoredFlakes:
    """The CI adapter's flake registry (`sortyard.lane.github.Flakes`) in Postgres."""

    def __init__(self, connect: Connect) -> None:
        self._connect = connect

    def registered(self, tenant: str, item: str, repository: str, tests: Iterable[str]) -> set[str]:
        wanted = sorted({str(t) for t in tests})
        if not wanted:
            return set()
        with self._connect() as conn:
            if not ready(conn):
                return set()
            project = _project(conn, tenant, item)
            if project is None:
                return set()
            rows = conn.execute(
                "SELECT test_id FROM sortyard.flake_registry WHERE workspace_id = %s"
                " AND project_id = %s AND repository = %s AND test_id = ANY(%s)",
                (tenant, project, repository, wanted),
            ).fetchall()
        return {str(row[0]) for row in rows} & set(wanted)

    def strike(
        self, tenant: str, item: str, repository: str, tests: Iterable[str], run_key: str
    ) -> dict[str, dict[str, Any]]:
        """A strike on each registered test of `tests` for the failed runs `run_key`, once per
        run key, in one transaction; each row as it is after (strikes, quarantined, ticket)."""
        rows: dict[str, dict[str, Any]] = {}
        with self._connect() as conn, conn.transaction():
            if not ready(conn):
                return rows
            project = _project(conn, tenant, item)
            if project is None:
                return rows
            for test in sorted(set(tests)):
                row = conn.execute(
                    "UPDATE sortyard.flake_registry SET strikes = strikes + 1,"
                    " struck_runs = array_append(struck_runs, %s),"
                    " quarantined_at = CASE WHEN strikes + 1 >= %s"
                    "   THEN COALESCE(quarantined_at, now()) ELSE quarantined_at END"
                    " WHERE workspace_id = %s AND project_id = %s AND repository = %s"
                    " AND test_id = %s AND NOT (%s = ANY(struck_runs))"
                    " RETURNING strikes, quarantined_at IS NOT NULL, ticket",
                    (run_key, STRIKES_TO_QUARANTINE, tenant, project, repository, test, run_key),
                ).fetchone()
                if row is None:  # struck for these runs before (or not registered): as it is
                    row = conn.execute(
                        "SELECT strikes, quarantined_at IS NOT NULL, ticket"
                        " FROM sortyard.flake_registry WHERE workspace_id = %s"
                        " AND project_id = %s AND repository = %s AND test_id = %s",
                        (tenant, project, repository, test),
                    ).fetchone()
                if row is not None:
                    rows[test] = {
                        "strikes": int(row[0]),
                        "quarantined": bool(row[1]),
                        "ticket": row[2],
                    }
        return rows

    def file_tickets(self, tenant: str, item: str, repository: str) -> dict[str, str]:
        """File a fix ticket for each quarantined test of the item's project and `repository`
        that has none; the tickets filed now, by test. Each in its own transaction, so one that
        fails leaves the others filed and is retried on the next pass."""
        with self._connect() as conn:
            if not ready(conn):
                return {}
            project = _project(conn, tenant, item)
            if project is None:
                return {}
            todo = [
                str(row[0])
                for row in conn.execute(
                    "SELECT test_id FROM sortyard.flake_registry WHERE workspace_id = %s"
                    " AND project_id = %s AND repository = %s"
                    " AND quarantined_at IS NOT NULL AND ticket IS NULL",
                    (tenant, project, repository),
                ).fetchall()
            ]
        filed: dict[str, str] = {}
        for test in todo:
            with self._connect() as conn, conn.transaction():
                oid = self._file(conn, tenant, item, project, repository, test)
            if oid is not None:
                filed[test] = oid
        return filed

    @staticmethod
    def _file(
        conn: Any, tenant: str, item: str, project: str, repository: str, test: str
    ) -> str | None:
        row = conn.execute(
            "SELECT ticket, strikes FROM sortyard.flake_registry WHERE workspace_id = %s"
            " AND project_id = %s AND repository = %s AND test_id = %s"
            " AND quarantined_at IS NOT NULL FOR UPDATE",
            (tenant, project, repository, test),
        ).fetchone()
        if row is None or row[0] is not None:  # filed already, under the row's lock
            return None
        strikes = int(row[1])
        where = conn.execute(
            "SELECT lane, base FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
            (tenant, item),
        ).fetchone()
        lane, base = (where[0], where[1]) if where is not None else (None, None)
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"backlog:{tenant}:{project}",))
        (bottom,) = conn.execute(
            "SELECT max(rank) FROM sortyard.backlog_entry"
            " WHERE workspace_id = %s AND project_id = %s AND state = 'open'",
            (tenant, project),
        ).fetchone()
        rank = (bottom or 0.0) + RANK_STEP
        # An ordinary generated id: random, so nothing about it is reserved or predictable.
        oid = f"flake-{secrets.token_hex(8)}"
        title = f"Fix or remove flaky test {test}"[:200]
        spec = {
            "outcome": (
                f"The flaky test {test} in {repository} is fixed (or removed with a reason), so "
                "it passes reliably and can leave quarantine."
            ),
            "cases": [
                f"CASE 1. {test} passes on repeated runs in {repository}.",
            ],
            "source": (
                f"Quarantined by the flake registry after {strikes} strikes, last on item {item}."
            ),
        }
        source = f"flake:{repository}:{test}"[:500]
        asked: dict[str, Any] = {
            "project_id": project,
            "source": source,
            "blocked_by": [],
            "title": title,
            "spec": spec,
            "lane": lane,
            "repository": repository,
            "base": base,
            "risk_tier": "medium",
        }
        made = conn.execute(
            "INSERT INTO sortyard.backlog_entry (workspace_id, id, project_id, title, spec, lane,"
            " repository, base, risk_tier, rank, source, created_hash)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " RETURNING created_at, updated_at",
            (
                tenant,
                oid,
                project,
                title,
                Jsonb(spec),
                lane,
                repository,
                base,
                "medium",
                rank,
                source,
                api_store.content_hash({"id": oid, **asked}),
            ),
        ).fetchone()
        conn.execute(
            "UPDATE sortyard.flake_registry SET ticket = %s WHERE workspace_id = %s"
            " AND project_id = %s AND repository = %s AND test_id = %s",
            (oid, tenant, project, repository, test),
        )
        after = {
            "id": oid,
            **asked,
            "rank": rank,
            "state": "open",
            "drop_reason": None,
            "created_at": made[0].isoformat(),
            "updated_at": made[1].isoformat(),
        }
        api_store.record(
            conn,
            tenant,
            FLAKE_FILER,
            "backlog_entry",
            oid,
            action="create",
            transition="create",
            before=None,
            after=after,
            facts={"flake": {"repository": repository, "test_id": test, "item": item}},
            channel="system",
        )
        return oid


class MemoryFlakes:
    """A flake registry in memory (tests, and a CI adapter with no store): the same rules."""

    def __init__(self, registered: Iterable[str] = ()) -> None:
        self.rows: dict[str, dict[str, Any]] = {
            t: {"strikes": 0, "runs": set(), "quarantined": False, "ticket": None}
            for t in registered
        }
        self.filed: list[str] = []

    def registered(self, tenant: str, item: str, repository: str, tests: Iterable[str]) -> set[str]:
        return {str(t) for t in tests} & set(self.rows)

    def strike(
        self, tenant: str, item: str, repository: str, tests: Iterable[str], run_key: str
    ) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for test in set(tests) & set(self.rows):
            row = self.rows[test]
            if run_key not in row["runs"]:
                row["runs"].add(run_key)
                row["strikes"] += 1
                row["quarantined"] |= row["strikes"] >= STRIKES_TO_QUARANTINE
            out[test] = {k: row[k] for k in ("strikes", "quarantined", "ticket")}
        return out

    def file_tickets(self, tenant: str, item: str, repository: str) -> dict[str, str]:
        filed: dict[str, str] = {}
        for test, row in self.rows.items():
            if row["quarantined"] and row["ticket"] is None:
                ticket = f"flake-{secrets.token_hex(8)}"
                row["ticket"] = filed[test] = ticket
                self.filed.append(ticket)
        return filed
