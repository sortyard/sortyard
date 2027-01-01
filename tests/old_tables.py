"""The state tables an item could start on before version 7, as such an item carries them.

From version 7 (DECISIONS.md SY-DEC-034) no limit counts rounds, and the loader reads no
repeat-finding limit, which only the tables before it declared (on fixing). An item started on
one carries its table as a record (`to_record`), rebuilt by `from_record` on every replay, so
it never meets the loader again. `old_table` makes that table from an old table's text, as the
loader of its day read it: the same finding twice, a round budget (`rounds`, none when left
out) and a time bound by risk tier, with the words its limit was recorded in.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import replace

from sortyard.kernel.states import Limit, StateTable, load, shipped_text

_REPEAT = re.compile(r'by = "repeat-finding"(, rounds = \d+)?')


def before_rounds() -> str:
    """The shipped table as it was before it counted fix rounds (sy-two-rounds-then-out), which
    the items admitted on it keep: a person answers the first held review of a fix's diff, and a
    finding raised again after two fixes had a route, `repeat-finding`, that no review takes now."""
    text = shipped_text()
    for now, then in (
        ("\nfix-rounds = 2\n", "\n"),
        (', refused = "decision" }', ', repeat-finding = "decision", refused = "decision" }'),
        (', "result-unreadable"], causes', ', "repeat-finding", "result-unreadable"], causes'),
        (
            "\n[states.escalated]",
            '\nrepeat-finding = ["restart", "withdraw", "wait"]\n\n[states.escalated]',
        ),
    ):
        assert text.count(now) == 1, now
        text = text.replace(now, then)
    return text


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
