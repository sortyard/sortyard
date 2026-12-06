"""Usage capture at the end of a stay (SY-DEC-029 (3), (6)): what the worker adds to its
attested answer. It runs in `sortyard-worker push`, on the command's standard output and exit
status as the agent container sealed them under the digest (SY-DEC-012): the only input.

Usage is evidence, not the outcome: nothing here fails the stay. No parser, output with no
usage, output the parser cannot read, or a parser that breaks: the stay has no usage (`None`,
never a record of zeros), and the reason is said on standard error. A price table that does
not load prices nothing: the tokens and a reported cost are still recorded (cost `unknown` or
as reported).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any

from sortyard.usage.discovery import parser_for
from sortyard.usage.ports import UsageParser, UsageUnreadable
from sortyard.usage.prices import PriceTable, load
from sortyard.usage.record import record, writable


def capture(
    agent: str,
    stdout: str,
    exit_code: int,
    *,
    model: str | None = None,
    wall_seconds: float | None = None,
    find: Callable[[str], UsageParser | None] = parser_for,
    table: Callable[[], PriceTable] = load,
) -> dict[str, Any] | None:
    """The usage record of a stay whose agent `agent` printed `stdout` and exited `exit_code`,
    or None when it gives none. `wall_seconds` is the worker's own measure of the stay, kept
    when the output gives none. A record that is not plain JSON (a number that is not finite,
    a string holding NUL or a lone surrogate) is none: it would be refused where the stay's
    detail is written."""
    if not agent:
        return None
    try:
        parser = find(agent)
        if parser is None:
            return None
        parsed = parser.parse(agent, stdout, exit_code)
        if parsed is None:
            return None
        try:
            prices = table()
        except Exception as error:  # no prices: the tokens and a reported cost still stand
            print(f"usage: no price table: {type(error).__name__}: {error}"[:500], file=sys.stderr)
            prices = PriceTable(version="", prices=())
        made = record(parsed, prices, model=model, wall_seconds=wall_seconds)
        json.dumps(made, allow_nan=False)  # ValueError on a number JSON cannot hold
        if not writable(made):  # a NUL or a lone surrogate, which jsonb refuses
            raise UsageUnreadable("the record holds a string jsonb cannot hold")
        return made
    except UsageUnreadable as error:
        print(f"usage: {agent} output not read: {error.reason}"[:500], file=sys.stderr)
    except Exception as error:  # a parser or the price file broke: still no failed stay
        print(f"usage: not recorded: {type(error).__name__}: {error}"[:500], file=sys.stderr)
    return None
