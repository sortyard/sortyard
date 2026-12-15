"""Eval Runner — deterministic evals and judges, deployed apart from the pipeline (design §4).

The first slice (sy-eval-runner-v2; roadmap component 16, SY-DEC-036 item 15). createEvalRun
holds a request in sortyard.eval_request (migration 0042); `run_once` takes the held requests
one at a time, oldest first, so evals never overlap on a runner, and for each, in one
transaction: runs the eval version's check, writes the sortyard.eval_run row (spec/
eval-run.schema.json), appends one ledger Event (transition eval-verdict, naming the run id,
the eval and the verdict) and deletes the request. A request is taken under a row lock that
skips locked rows, so a second pass never records it again.

An eval whose method is agent-judge or human is not run here: its verdict is absent with
absent_reason method-not-run. Verdicts are advisory: nothing gates on them.

The one check shipped is `merged-unattended` (owner intent I132's measure, per item): the
subject is an item id. pass when the item ended in a state its pinned table marks lifecycle
merged and no stay on its timeline was owned by a person; fail when it ended otherwise or a
stay was a person's; absent (not-ended) while it has not ended, and absent (no-subject) when
the id names no item of the workspace. Its evidence is the ledger Events of the item's stays,
read from its own timeline (DESIGN §3.8: assembled mechanically from the item's facts).
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import FrameType
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from sortyard.api import store
from sortyard.kernel.item import PERSON_OWNER
from sortyard.kernel.states import merged_states

SUMMARY = (
    "Eval Runner — deterministic evals and judges, deployed apart from the pipeline (design §4)."
)

log = logging.getLogger("sortyard.eval-runner")

#: Who records a run: a machine action, on behalf of the workspace's system principal.
ACTOR: dict[str, str] = {"kind": "system", "id": "eval-runner"}
#: The ledger Event of a recorded run.
VERDICT_TRANSITION = "eval-verdict"

NOT_ENDED = "not-ended"
NO_SUBJECT = "no-subject"
METHOD_NOT_RUN = "method-not-run"


@dataclass(frozen=True)
class Result:
    """What a check found: its verdict, the evidence it read, and why when absent."""

    verdict: str
    evidence: list[dict[str, str]] = field(default_factory=list)
    absent_reason: str | None = None


Check = Callable[[psycopg.Connection[Any], str, str], Result]


def merged_unattended(conn: psycopg.Connection[Any], workspace_id: str, item_id: str) -> Result:
    """I132's measure for one item: merged with no one in the loop."""
    row = conn.execute(
        "SELECT i.state, i.state_kind, COALESCE(s.merged_states, %s)"
        " FROM sortyard.item AS i LEFT JOIN sortyard.item_spec AS s"
        "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
        " WHERE i.workspace_id = %s AND i.id = %s",
        [merged_states(), workspace_id, item_id],
    ).fetchone()
    if row is None:
        return Result("absent", absent_reason=NO_SUBJECT)
    state, kind, merged = row
    stays = conn.execute(
        "SELECT owner, event_id FROM sortyard.item_run"
        " WHERE workspace_id = %s AND item_id = %s ORDER BY sequence",
        [workspace_id, item_id],
    ).fetchall()
    evidence = [{"kind": "event", "ref": str(event_id)} for _, event_id in stays]
    if kind != "terminal":
        return Result("absent", evidence, NOT_ENDED)
    attended = any(owner == PERSON_OWNER for owner, _ in stays)
    passed = state in (merged or []) and not attended
    return Result("pass" if passed else "fail", evidence)


#: The checks this runner ships, by the name a deterministic eval's `check` gives.
CHECKS: Mapping[str, Check] = {"merged-unattended": merged_unattended}
#: The subject each check reads its subject_ref as: an eval naming a check must declare it.
CHECK_SUBJECTS: Mapping[str, str] = {"merged-unattended": "chain"}


def _run(conn: psycopg.Connection[Any], definition: Mapping[str, Any], subject: str) -> Result:
    if definition.get("method") != "deterministic":
        return Result("absent", absent_reason=METHOD_NOT_RUN)
    name = str(definition.get("check"))
    check = CHECKS.get(name)
    # Refused at definition time; a version written before is not run, nor is a check run on
    # a subject other than the one it reads (it would judge an unrelated item).
    if check is None or definition.get("subject") != CHECK_SUBJECTS.get(name):
        return Result("absent", absent_reason=METHOD_NOT_RUN)
    return check(conn, str(definition["workspace_id"]), subject)


_TAKE = (
    "SELECT r.workspace_id, r.id, r.subject_ref, e.doc"
    " FROM sortyard.eval_request AS r"
    " JOIN sortyard.eval AS e ON (e.workspace_id, e.id, e.version)"
    "   = (r.workspace_id, r.eval_id, r.eval_version)"
    " ORDER BY r.requested_at, r.position LIMIT 1 FOR UPDATE OF r SKIP LOCKED"
)


def run_one(conn: psycopg.Connection[Any], host: str) -> str | None:
    """Record the oldest held request, in the caller's transaction; its run id, or None when
    none is held."""
    row = conn.execute(_TAKE).fetchone()
    if row is None:
        return None
    workspace_id, run_id, subject, definition = row
    result = _run(conn, definition, subject)
    ref = {"id": definition["id"], "version": definition["version"]}
    run: dict[str, Any] = {
        "id": run_id,
        "workspace_id": workspace_id,
        "eval": ref,
        "subject_ref": subject,
        "verdict": result.verdict,
        "evidence": result.evidence,
        **({"absent_reason": result.absent_reason} if result.absent_reason else {}),
        "host": host,
        "ran_at": store.now(),
    }
    conn.execute("INSERT INTO sortyard.eval_run (doc) VALUES (%s)", [Jsonb(run)])
    store.append_event(
        conn,
        workspace_id,
        ACTOR,
        "eval_run",
        run_id,
        VERDICT_TRANSITION,
        after=result.verdict,
        facts={
            "run_id": run_id,
            "eval": ref,
            "subject_ref": subject,
            "verdict": result.verdict,
            **({"absent_reason": result.absent_reason} if result.absent_reason else {}),
        },
        refs=[f"eval-run:{run_id}"],
    )
    conn.execute("DELETE FROM sortyard.eval_request WHERE id = %s", [run_id])
    return str(run_id)


def run_once(connect: Callable[[], psycopg.Connection[Any]], host: str | None = None) -> list[str]:
    """Record every held request, one at a time, oldest first, each in its own transaction;
    the run ids recorded."""
    name = host or socket.gethostname()
    recorded: list[str] = []
    with connect() as conn:
        while True:
            with conn.transaction():
                run_id = run_one(conn, name)
            if run_id is None:
                return recorded
            log.info("recorded eval run %s", run_id)
            recorded.append(run_id)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sortyard-eval-runner", description=SUMMARY)
    parser.add_argument("--once", action="store_true", help="run one pass and exit")
    parser.add_argument("--interval", type=float, default=30.0, help="seconds between passes")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    from sortyard.services import api as api_service

    database = {k: v for k, v in os.environ.items() if k.startswith("SORTYARD_DATABASE_")}
    conninfo = api_service.Config.from_env(database).conninfo()

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(conninfo, autocommit=True)

    stop = threading.Event()

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        log.info("received signal %d, stopping", signum)
        stop.set()

    if not args.once:
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
    while not stop.is_set():
        try:
            run_once(connect)
        except psycopg.Error as error:
            log.warning("pass failed: %s", error)
            if args.once:
                return 1
        if args.once:
            break
        stop.wait(args.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
