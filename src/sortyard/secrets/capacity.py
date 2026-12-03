"""Which stored credentials are out of capacity (SY-DEC-030; migration 0014).

A Job that ran on a stored credential and answered `capacity` marks it out of capacity until a
time, for the write it ran on (`marker`: the store's updated_at and revision of it). The mark
counts while that time is ahead and the credential has not been written since; a rotation or a
removal ends it. The kernel writes marks (sortyard.services.credential_pool); the API reads them
for the credential list. Never a value.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import psycopg

Connect = Callable[[], "psycopg.Connection[Any]"]

MARKS = "SELECT slot, marker, until FROM sortyard.credential_capacity WHERE slot = ANY(%s)"
EXHAUST = (
    "INSERT INTO sortyard.credential_capacity (slot, marker, until) VALUES (%s, %s, %s)"
    " ON CONFLICT (slot) DO UPDATE SET marker = excluded.marker, until = excluded.until,"
    " recorded_at = now()"
)


def marker_of(found: Mapping[str, Any]) -> str:
    """What changes when a credential is written again: its write stamp, revision and
    generation (a token new with every write, where the store keeps one)."""
    parts = (found.get("updated_at"), found.get("revision") or "", found.get("generation") or "")
    return "|".join(str(part) for part in parts)


def out_of_capacity(
    connect: Connect, credentials: Mapping[str, Mapping[str, Any]], now: float
) -> dict[str, datetime]:
    """Of `credentials` (slot -> what the store lists of it), those out of capacity at `now`,
    with when each is back."""
    if not credentials:
        return {}
    with connect() as conn:
        return marked(conn, credentials, now)


def marked(
    conn: psycopg.Connection[Any], credentials: Mapping[str, Mapping[str, Any]], now: float
) -> dict[str, datetime]:
    """`out_of_capacity` on an open connection (the API's request transaction)."""
    if not credentials:
        return {}
    rows = conn.execute(MARKS, [list(credentials)]).fetchall()
    at = datetime.fromtimestamp(now, UTC)
    return {
        slot: until
        for slot, marker, until in rows
        if until > at and marker == marker_of(credentials[slot])
    }
