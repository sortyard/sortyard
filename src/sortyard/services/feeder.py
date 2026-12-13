"""sortyard-feeder: a lane that opts in admits its next backlog entry whenever it has room.

Owner intent I127: no person has to be there for work to start. A lane listed in the feeder
file is fed. On each pass, for each fed lane, the feeder counts the lane's items that have not
ended (`sortyard.item` by `item_spec.lane`, state kind not `terminal`: queued, in work, waiting
or just admitted). While that count is under the lane's `slots` (its capability file), it
admits the lane's next ready open backlog entry through the API (`admitBacklogEntry`), so every
admission check applies and the admission is in the audit log under the lane's operator token.
A lane not listed is never fed: feeding is off by default.

An entry is ready when:

- it is open, in the fed project, and names the fed lane;
- every entry or item it is blocked by is an item in a merged state (its pinned table's, else
  the shipped table's), so an entry never takes a slot only to wait;
- it was not refused before as it stands now (below).

Entries are taken in rank order (smaller first), then oldest first.

**A refusal is remembered, not retried every pass.** An admission the API refuses (4xx) is
recorded in `sortyard.backlog_admit_refusal` with the status, the API's reason and the entry's
`updated_at` at the time, and the feeder goes on to the next entry. The entry is tried again
once it changes (any write to it moves `updated_at`: an edit, a rank move) or after
`RETRY_AFTER` (a refusal can depend on more than the entry: a blocker, a lane file). The table
is where reports and the console read why an entry is not being picked up. An API that does
not answer, or answers 5xx, ends that lane's pass without recording anything: the next pass
tries again.

Where it sits: like `sortyard-red-main` (SY-DEC-014), outside the counted kernel packages, a
client of the API. It reads the database for counts and candidates, writes only its refusal
table, and issues itself a short-lived break-glass operator token for each fed lane's role
binding, naming the accountable human the feeder file gives (SY-DEC-028 (4).3).

Configuration (environment and mounted files). A required setting that is missing exits with
status 2 and names it.

  SORTYARD_FEEDER_CONFIG            required  the feeder file (TOML, below)
  SORTYARD_LANES_DIR                required  the lane capability files (*.toml), as the API's
  SORTYARD_API_URL                  required  the API's base URL, e.g. http://sortyard-api:8080
  SORTYARD_WORKSPACE                required  the workspace the entries and items are in
  SORTYARD_DATABASE_*                         as for sortyard-api (HOST, PORT, NAME, USER and
                                              PASSWORD required)
  SORTYARD_FEEDER_INTERVAL_SECONDS            seconds between passes (default 60)

The feeder file:

  version = 1
  [[lanes]]
  lane = "sortyard"                # a lane capability file; its `slots` is how many it runs
  project = "sortyard"             # the project whose backlog entries feed it
  role-binding = "rb-feeder"       # an operator binding to that project
  on-behalf-of = "lead"            # the accountable human its tokens name
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import signal
import sys
import threading
import tomllib
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from types import FrameType
from typing import Any

import psycopg

from sortyard.kernel.capabilities import Lane
from sortyard.kernel.states import merged_states
from sortyard.kernel.store import pins_ready
from sortyard.services import api as api_service
from sortyard.services.red_main import ApiError, KernelApi, OperatorTokens

log = logging.getLogger("sortyard.feeder")

#: How long a refusal stands for an entry that has not changed.
RETRY_AFTER = timedelta(hours=6)
#: The most entries one lane's pass looks at past its free slots (refusals included).
LOOK_AHEAD = 20

_ACTIVE = (
    "SELECT count(*) FROM sortyard.item AS i JOIN sortyard.item_spec AS s"
    "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
    " WHERE i.workspace_id = %(ws)s AND s.lane = %(lane)s"
    "   AND i.state_kind IS DISTINCT FROM 'terminal'"
)


def _ready(pinned: bool) -> str:
    merged = "COALESCE(bs.merged_states, %(merged)s)" if pinned else "%(merged)s"
    spec_join = (
        " LEFT JOIN sortyard.item_spec AS bs"
        " ON (bs.workspace_id, bs.item_id) = (b.workspace_id, b.id)"
        if pinned
        else ""
    )
    return (
        "SELECT e.id, e.updated_at FROM sortyard.backlog_entry AS e"
        " LEFT JOIN sortyard.backlog_admit_refusal AS r"
        "   ON (r.workspace_id, r.entry_id) = (e.workspace_id, e.id)"
        " WHERE e.workspace_id = %(ws)s AND e.project_id = %(project)s AND e.lane = %(lane)s"
        "   AND e.state = 'open'"
        "   AND (r.entry_id IS NULL OR r.entry_updated_at <> e.updated_at"
        "        OR r.refused_at < now() - %(retry)s)"
        "   AND NOT EXISTS (SELECT 1 FROM unnest(e.blocked_by) AS blocker(id)"
        "                   WHERE NOT EXISTS (SELECT 1 FROM sortyard.item AS b" + spec_join + ""
        "                                     WHERE b.workspace_id = e.workspace_id"
        "                                       AND b.id = blocker.id"
        f"                                       AND b.state = ANY({merged})))"
        " ORDER BY e.rank, e.created_at LIMIT %(limit)s"
    )


_REFUSED = (
    "INSERT INTO sortyard.backlog_admit_refusal"
    " (workspace_id, entry_id, entry_updated_at, status, reason)"
    " VALUES (%(ws)s, %(entry)s, %(updated)s, %(status)s, %(reason)s)"
    " ON CONFLICT (workspace_id, entry_id) DO UPDATE SET"
    "  entry_updated_at = excluded.entry_updated_at, status = excluded.status,"
    "  reason = excluded.reason, refused_at = now()"
)


@dataclass(frozen=True)
class Fed:
    """A lane the feeder fills, and the project whose entries it takes."""

    lane: Lane
    project: str
    role_binding: str
    on_behalf_of: str


def load_fed(text: str, lanes: Mapping[str, Lane]) -> list[Fed]:
    """The feeder file; `ValueError` for one that cannot be read in full, an unknown lane, or a
    lane fed twice (its slots would be counted twice)."""
    raw = tomllib.loads(text)
    entries = raw.get("lanes")
    if raw.get("version") != 1 or set(raw) - {"version", "lanes"} or not isinstance(entries, list):
        raise ValueError("a feeder file is {version = 1, lanes = [...]}")
    keys = ("lane", "project", "role-binding", "on-behalf-of")
    fed: list[Fed] = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != set(keys):
            raise ValueError(f"a fed lane has exactly the keys {list(keys)}: {entry!r}")
        if not all(isinstance(entry[key], str) and entry[key] for key in keys):
            raise ValueError(f"a fed lane's keys are non-empty strings: {entry!r}")
        lane = lanes.get(entry["lane"])
        if lane is None:
            raise ValueError(f"no lane capability file for lane {entry['lane']!r}")
        if any(f.lane.name == lane.name for f in fed):
            raise ValueError(f"lane {lane.name!r} is fed twice")
        fed.append(Fed(lane, entry["project"], entry["role-binding"], entry["on-behalf-of"]))
    return fed


@dataclass(frozen=True)
class Admitted:
    lane: str
    entry: str
    status: int  # 201 admitted, or the refusal's status
    reason: str = ""


class BacklogApi(KernelApi):
    """The backlog operation the feeder calls (spec/openapi.json, admitBacklogEntry)."""

    def admit_entry(self, entry: str) -> tuple[int, Any]:
        """201 admitted (200: it was already); anything else as answered."""
        return self._call("POST", f"/backlog/{urllib.parse.quote(entry, safe='')}/admit", {})


class Feeder:
    def __init__(
        self,
        connect: Callable[[], psycopg.Connection[Any]],
        workspace: str,
        apis: Mapping[str, BacklogApi],
        fed: Sequence[Fed],
    ) -> None:
        self.connect, self.workspace, self.apis, self.fed = connect, workspace, apis, fed

    def run_once(self) -> list[Admitted]:
        done: list[Admitted] = []
        for lane in self.fed:
            done.extend(self.feed(lane))
        return done

    def feed(self, fed: Fed) -> list[Admitted]:
        values = {"ws": self.workspace, "lane": fed.lane.name, "project": fed.project}
        with self.connect() as conn:
            row = conn.execute(_ACTIVE, values).fetchone()
            free = fed.lane.slots - int(row[0] if row else 0)
            if free <= 0:
                return []
            query = _ready(pins_ready(conn))
            params = {
                **values,
                "merged": merged_states(),
                "retry": RETRY_AFTER,
                "limit": free + LOOK_AHEAD,
            }
            candidates = conn.execute(query, params).fetchall()
        done: list[Admitted] = []
        api = self.apis[fed.lane.name]
        for entry, updated in candidates:
            if free <= 0:
                break
            try:
                status, reply = api.admit_entry(entry)
            except ApiError as error:
                log.warning("lane %s: %s; trying again next pass", fed.lane.name, error)
                break
            if status in (200, 201):
                free -= 1
                done.append(Admitted(fed.lane.name, entry, status))
                log.info("lane %s: admitted %s", fed.lane.name, entry)
                continue
            if status >= 500 or status in (401, 429):
                why = "lane %s: the API answered %d; trying again next pass"
                log.warning(why, fed.lane.name, status)
                break
            reason = _reason(reply)
            with self.connect() as conn:
                conn.execute(
                    _REFUSED,
                    {
                        "ws": self.workspace,
                        "entry": entry,
                        "updated": updated,
                        "status": status,
                        "reason": reason,
                    },
                )
            done.append(Admitted(fed.lane.name, entry, status, reason))
            log.info("lane %s: %s refused (%d): %s", fed.lane.name, entry, status, reason)
        return done


def _reason(reply: Any) -> str:
    """The API's reasons for a refusal, as one line (at most 1000 characters)."""
    if not isinstance(reply, Mapping):
        return "no reason given"
    reasons = reply.get("reasons")
    if isinstance(reasons, list) and reasons:
        text = "; ".join(str(r) for r in reasons)
    else:
        text = str(reply.get("detail") or "no reason given")
    return text[:1000]


REQUIRED = (
    "SORTYARD_FEEDER_CONFIG",
    "SORTYARD_LANES_DIR",
    "SORTYARD_API_URL",
    "SORTYARD_WORKSPACE",
    "SORTYARD_DATABASE_HOST",
    "SORTYARD_DATABASE_NAME",
    "SORTYARD_DATABASE_USER",
    "SORTYARD_DATABASE_PASSWORD",
)


def build(env: Mapping[str, str]) -> tuple[Feeder, float]:
    """The feeder and its interval from the environment; `ValueError` names what is wrong."""
    missing = [name for name in REQUIRED if not env.get(name)]
    if missing:
        raise ValueError(f"required settings missing: {', '.join(missing)}")
    lanes = api_service.load_lanes(env["SORTYARD_LANES_DIR"])
    fed = load_fed(pathlib.Path(env["SORTYARD_FEEDER_CONFIG"]).read_text(), lanes)
    database = {name: value for name, value in env.items() if name.startswith("SORTYARD_DATABASE_")}
    conninfo = api_service.Config.from_env(database).conninfo()

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(conninfo, autocommit=True)

    apis = {
        f.lane.name: BacklogApi(
            env["SORTYARD_API_URL"],
            env["SORTYARD_WORKSPACE"],
            OperatorTokens(connect, f.role_binding, f.on_behalf_of),
        )
        for f in fed
    }
    interval = float(env.get("SORTYARD_FEEDER_INTERVAL_SECONDS") or 60)
    return Feeder(connect, env["SORTYARD_WORKSPACE"], apis, fed), interval


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sortyard-feeder", description=__doc__.split("\n")[0])
    parser.add_argument("--once", action="store_true", help="run one pass and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        feeder, interval = build(os.environ)
    except (ValueError, OSError, tomllib.TOMLDecodeError) as error:
        print(f"sortyard-feeder: {error}", file=sys.stderr)
        return 2
    stop = threading.Event()

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        log.info("received signal %d, stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log.info("feeding lanes %s", [f.lane.name for f in feeder.fed])
    while not stop.is_set():
        try:
            feeder.run_once()
        except (psycopg.Error, ValueError) as error:
            log.warning("pass failed: %s", error)
        if args.once:
            break
        stop.wait(interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
