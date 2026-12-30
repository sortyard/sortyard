"""The state tables an item could start on before version 7, as such an item carries them.

From version 7 (DECISIONS.md SY-DEC-034) no limit counts rounds, and the loader reads no
repeat-finding limit, which only the tables before it declared (on fixing). An item started on
one carries its table as a record (`to_record`), rebuilt by `from_record` on every replay, so
it never meets the loader again. `old_table` makes that table from an old table's text, as the
loader of its day read it: the same finding twice, a round budget (`rounds`, none when left
out) and a time bound by risk tier, with the words its limit was recorded in.
"""

from __future__ import annotations

import pathlib
import re
import tomllib
from dataclasses import replace
from typing import Any

from sortyard.kernel.states import Limit, StateTable, load

#: The table shipped before SY-DEC-049, byte for byte: a review of a fix's diff is held for a person
#: (`unanswered-after-fix`) or sent back to the design (`repeat-finding`). Items under way keep
#: it, so a test of what it does adopts it, or gives it as its item's table, beside the shipped one.
HELD_TEXT = (pathlib.Path(__file__).parent / "item_states_held.toml").read_text()

_REPEAT = re.compile(r'by = "repeat-finding"(, rounds = \d+)?')


def held_table() -> StateTable:
    """The table of `HELD_TEXT`."""
    return load(HELD_TEXT)


def adopt_held(api: Any) -> None:
    """The workspace of `api` adopts `HELD_TEXT`: the items admitted then are pinned to it, as
    those under way are, while the deployment's default is the shipped table."""
    body = {"text": HELD_TEXT, "reason": "the table items under way keep"}
    reply = api.ws("POST", "/definitions/state-table/versions", "operator", body)
    assert reply.status == 201, reply.body


def old_table(text: str) -> StateTable:
    """The table of an old text whose limits may be repeat-finding ones."""
    raw = tomllib.loads(text)["states"]
    table = load(_REPEAT.sub('by = "risk-tier"', text))
    states = dict(table.states)
    for name, body in raw.items():
        declared = body.get("limit")
        if not isinstance(declared, dict) or declared.get("by") != "repeat-finding":
            continue
        rounds = int(declared.get("rounds", 0))
        tiers = ", ".join(f"{k} {v}" for k, v in declared.items() if k not in ("by", "rounds"))
        budget = f", more than {rounds} findings" if rounds else ""
        words = f"the same finding twice{budget}, or by risk tier: {tiers}"
        by_tier = states[name].limit.by_tier  # type: ignore[union-attr]
        limit = Limit("repeat-finding", words, by_tier=by_tier, rounds=rounds)
        states[name] = replace(states[name], limit=limit)
    return replace(table, states=states)
