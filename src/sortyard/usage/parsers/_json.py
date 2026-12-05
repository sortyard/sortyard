"""Reading JSON lines out of an agent's standard output."""

from __future__ import annotations

import json
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from typing import Any

from sortyard.usage.ports import UsageUnreadable


def objects(stdout: str) -> Iterator[dict[str, Any]]:
    """Each line of `stdout` that is one JSON object, in order; other lines are skipped. Lines
    end at a newline only (JSON lines): a JSON string may hold any other line separator
    (U+2028, U+0085, a form feed) as it is, which `str.splitlines` would split it at. A line
    nested too deep to decode (`RecursionError`) is skipped like any other line that is not
    JSON: it does not lose the usage the other lines give."""
    for line in stdout.split("\n"):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            found = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(found, dict):
            yield found


def count(source: Any, name: str, default: int | None = None) -> int:
    """The token count `name` of `source`; `UsageUnreadable` when it is not one."""
    value = source.get(name, default) if isinstance(source, dict) else default
    if value is None or isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise UsageUnreadable(f"{name} is not a token count: {value!r}")
    return value


def money(value: Any) -> Decimal:
    """A reported amount; `UsageUnreadable` when it is not one."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise UsageUnreadable(f"the reported cost is not an amount: {value!r}")
    try:
        found = Decimal(str(value))
    except InvalidOperation as error:
        raise UsageUnreadable(f"the reported cost is not an amount: {value!r}") from error
    if not found.is_finite() or found < 0:
        raise UsageUnreadable(f"the reported cost is not an amount: {value!r}")
    return found
