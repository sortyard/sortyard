"""Shared pieces of the kernel's database tests: a fresh migrated Postgres with two tenants,
admission straight through the kernel, and transitions recorded as the item workflow does."""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

import psycopg
import psycopg.conninfo
from psycopg.types.json import Jsonb

from sortyard.kernel.admission import Admission, admit
from sortyard.kernel.capabilities import Lane
from sortyard.kernel.ledger import Ledger
from tests.api_harness import INSTALLATION, OTHER_WS, WS, project
from tests.pg import migrated_database
from tests.verify_table import verify_table

Connect = Callable[[], "psycopg.Connection[Any]"]
PROJECTS = {WS: "proj-a", OTHER_WS: "proj-theirs"}  # each tenant's one project
SPEC = {
    "runner": "local-agent",
    "outcome": "it works",
    "acceptance": [{"test": "tests/test_it.py", "name": "it works"}],
}


def database() -> Iterator[Connect]:
    """A fresh migrated database with two tenants; yields how to connect to it."""
    for made in migrated_database():
        opener = functools.partial(
            psycopg.connect, psycopg.conninfo.make_conninfo(dbname=made.name)
        )
        with opener(autocommit=True) as conn:
            conn.execute(
                "INSERT INTO sortyard.installation (doc) VALUES (%s)", [Jsonb(INSTALLATION)]
            )
            for tenant in (WS, OTHER_WS):
                doc = {"id": tenant, "installation_id": INSTALLATION["id"], "name": tenant}
                conn.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(doc)])
                mine = {**project(PROJECTS[tenant]), "workspace_id": tenant}
                conn.execute("INSERT INTO sortyard.project (doc) VALUES (%s)", [Jsonb(mine)])
        yield opener


class _Kept(psycopg.Connection[Any]):
    """A connection that outlives its `with` blocks: autocommit, so each statement is its own
    transaction, as it is on a connection opened for it."""

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        pass


@contextmanager
def kept(connect: Connect) -> Iterator[Connect]:
    """`connect`'s database through one connection, for setup whose writes are each one
    statement (`enter`, `Ledger.create_item`): opening a connection for every write was most of
    such a test's time. Not for code under test that relies on a transaction of its own."""
    with connect() as first:
        dsn = first.info.dsn
    conn = _Kept.connect(dsn, autocommit=True)
    try:
        yield lambda: conn
    finally:
        conn.close()


def admitted(
    connect: Connect, lanes: dict[str, Lane], item: str, *, lane: str, tenant: str = WS, **more: Any
) -> None:
    """Admit an item through the kernel's own admission, as the API service does."""
    repository = next(iter(lanes[lane].repositories))
    asked = Admission(
        tenant=tenant,
        item=item,
        project=PROJECTS[tenant],
        title=f"Item {item}",
        lane=lane,
        repository=repository,
        spec=SPEC,
        **more,
    )
    with connect() as conn:
        assert admit(conn, lanes, asked)


def enter(
    connect: Connect,
    item: str,
    state: str,
    *,
    tenant: str = WS,
    releases: bool | None = None,
    **fields: Any,
) -> int:
    """Record that the item entered `state`, as its workflow's record step would; the
    transition's sequence, which is the stay's dispatch number unless `fields` says otherwise.
    With `releases`, what the stay does to the item's grant is written with it, as the kernel's
    record step writes it (`sortyard.lane.runtime.slot`)."""
    moved = transition(connect, item, state, tenant=tenant, **fields)
    record(connect, moved, releases)
    return int(moved["sequence"])


def transition(
    connect: Connect, item: str, state: str, *, tenant: str = WS, **fields: Any
) -> dict[str, Any]:
    """The item workflow's transition of the item into `state`, as its record step is given it."""
    declared = verify_table().state(state)
    with connect() as conn:
        row = conn.execute(
            "SELECT sequence, state, state_kind FROM sortyard.item"
            " WHERE workspace_id = %s AND id = %s",
            (tenant, item),
        ).fetchone()
    assert row is not None
    sequence: int = row[0] + 1
    return {
        "item": item,
        "tenant": tenant,
        "sequence": sequence,
        "state": state,
        "state_kind": declared.kind,
        "lifecycle": declared.lifecycle,
        "owner": declared.owner,
        "limit": declared.limit.text if declared.limit else None,
        "reason": declared.reason,
        "entered_at": datetime.now(UTC).isoformat(),
        "from_state": row[1],
        "from_kind": row[2],
        "cause": "start" if sequence == 1 else "outcome",
        "dispatch": sequence,
        "attempt": 1,
        "action": None,
        "detail": {},
        "deadline": None,
        **fields,
    }


def record(connect: Connect, transition: dict[str, Any], releases: bool | None = None) -> None:
    """The record step's database writes for one transition (a retry of one already recorded
    included): with `releases`, the stay's grant change in the same transaction."""
    from sortyard.lane.runtime import slot

    then = None if releases is None else (lambda conn: slot(conn, transition, releases))
    Ledger(connect).record(transition, then=then)
