"""Who moved the branch under a discarded review (SY-DEC-040 question 3, plan item X2 / P11).

A review is discarded when the worker finds the item's branch moved past the commit it reviewed:
the reviewing stay ends with the outcome `moved` (back to checking). The records say which
actor could have moved it. An item is in one state at a time, so while a reviewing stay is
open no other stay of the item is open: a kernel actor that writes the branch then is a pod of
an earlier stay that writes (an `executor` stay: building, fixing, fixing-checks) whose Job was
still alive, that is whose deadline (the Job's deadline is its stay's limit) had not passed
when the review opened. When no such stay is in the records, the branch was moved by an actor
outside the item's stays: a person, another tool with push rights, or the base merged in
through GitHub.

`attribute` judges rows of `sortyard.item_run`, each with the outcome its transition's ledger
Event records (`facts.outcome`); `discarded_reviews` reads them from Postgres;
`sortyard-branch-movers` (`main`) prints the judgement as JSON. Nothing here writes.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row

# The owners whose stays push to the item's branch (sortyard.lane.worker: the executor builds
# and fixes; the reviewer reads only).
WRITERS = frozenset({"executor"})
EARLIER_STAY, OUTSIDE = "earlier-stay", "outside-the-kernel"
# The review's outcome when the branch moved past the head it reviewed. The run it leads to has
# `cause = outcome`; the outcome itself is a fact of the transition's ledger Event.
MOVED = "moved"

RUNS = """
SELECT r.workspace_id, r.item_id, r.sequence, r.state, r.owner, r.from_state, r.cause,
       e.doc -> 'facts' ->> 'outcome' AS outcome, r.dispatch, r.entered_at, r.left_at, r.deadline
FROM sortyard.item_run AS r
LEFT JOIN sortyard.event AS e ON e.id = r.event_id
WHERE (%(workspace)s::text IS NULL OR r.workspace_id = %(workspace)s)
ORDER BY r.workspace_id, r.item_id, r.sequence
"""


def attribute(runs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Each discarded review in `runs` (item_run rows, any order), with the actor that could
    have moved the branch: `earlier-stay` naming the writing stays whose pods were alive when
    the review opened, else `outside-the-kernel`."""
    by_item: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for run in runs:
        by_item.setdefault((str(run["workspace_id"]), str(run["item_id"])), []).append(run)
    found: list[dict[str, Any]] = []
    for (workspace, item), rows in sorted(by_item.items()):
        rows = sorted(rows, key=lambda r: int(r["sequence"]))
        for review, after in itertools.pairwise(rows):
            if not (
                review["state"] == "reviewing"
                and after["from_state"] == "reviewing"
                and after.get("outcome") == MOVED
            ):
                continue
            opened: datetime = review["entered_at"]
            alive = [
                {"sequence": run["sequence"], "state": run["state"], "dispatch": run["dispatch"]}
                for run in rows
                if run["sequence"] < review["sequence"]
                and run["owner"] in WRITERS
                and run["deadline"] is not None
                and run["deadline"] > opened
            ]
            found.append(
                {
                    "workspace_id": workspace,
                    "item_id": item,
                    "review": {"sequence": review["sequence"], "dispatch": review["dispatch"]},
                    "actor": EARLIER_STAY if alive else OUTSIDE,
                    "stays": alive,
                }
            )
    return found


def discarded_reviews(conninfo: str, workspace: str | None = None) -> list[dict[str, Any]]:
    """`attribute` over the item_run rows in the database (of one workspace, when named)."""
    with psycopg.connect(conninfo, row_factory=dict_row) as conn:
        runs = conn.execute(RUNS, {"workspace": workspace}).fetchall()
    return attribute(runs)


def summary(found: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The count of discarded reviews by actor, and by item."""
    actors: dict[str, int] = {}
    items: dict[str, int] = {}
    for review in found:
        actors[review["actor"]] = actors.get(review["actor"], 0) + 1
        items[review["item_id"]] = items.get(review["item_id"], 0) + 1
    return {"discarded": len(found), "by_actor": actors, "by_item": items}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sortyard-branch-movers", description=__doc__)
    parser.add_argument("--workspace", help="only this workspace's items")
    parser.add_argument("--database", default=os.environ.get("SORTYARD_DATABASE_URL", ""))
    args = parser.parse_args(argv)
    found = discarded_reviews(args.database, args.workspace)
    json.dump({"summary": summary(found), "reviews": found}, sys.stdout, default=str, indent=1)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
