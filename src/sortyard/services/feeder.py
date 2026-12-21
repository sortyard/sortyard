"""sortyard-feeder: a lane that opts in admits its next backlog entry whenever it has room.

Owner intent I127: no person has to be there for work to start. A lane listed in the feeder
file is fed. On each pass, for each fed lane, the feeder counts the lane's free slots as the
scheduler sees them (`sortyard.kernel.scheduler`, every workspace): the lane's `slots` (its
capability file) less the slots held by items that have not ended, less the queued items ready
to take one. An item blocked by one that has not merged holds no slot, so it does not stop the
feeding. While a slot is left, it admits the lane's next ready open backlog entry through the
API (`admitBacklogEntry`), so every admission check applies and the admission is in the audit
log under the lane's operator token.
A lane not listed is never fed: feeding is off by default.

An entry is ready when:

- it is open, in the fed project, and names the fed lane;
- its spec says `runner = "platform"` (`sortyard.kernel.admission.PLATFORM_RUNNER`, the runner
  whose specs admission holds to named cases and an out-of-scope list): work specified well
  enough for the queue to build unattended. An entry with no runner takes its lane's default,
  the first of the lane file's `runners` (sy-runner-defaults-from-lane), and is fed when that
  is one the feeder takes. It admits naming the runner it chose the entry by, and the API
  refuses (409) to admit it on another, so a lane file the API reads newer than this feeder
  (its default changed to local-agent) never starts work a person takes. One with
  `runner = "local-agent"` (design, security, credentials, installs: work a person or a
  local agent does) is never admitted by the feeder.
  The runner is set like any other part of the entry (updateBacklogEntry, `spec.runner`).
  The backlog refuses an entry whose lane runs no runner matching its spec.runner, unless it
  is parked, and a read of one entry says whether it is admittable and
  why not (sy-backlog-refuses-unpickable). A parked entry (`spec.parked`, or the findings
  filer's `held`: true or a reason) is never admitted by the feeder, whatever its runner.
  A lane that says `take-asks = true` (its capability file's `runners` lists "ask", exactly
  then) takes `runner = "ask"` too: an outcome a person wants,
  whose spec of record the project's spec stage writes before any build (SY-DEC-045); the
  stage runs in the item's lane slot, so asks are never admitted faster than the lane works;
- every entry or item it is blocked by is an item in a merged state (its pinned table's, else
  the shipped table's), so an entry never takes a slot only to wait; an entry it is blocked by
  stands for the item it was admitted as, which may have a fresh id (below);
- it was not refused before as it stands now (below);
- it was not created by a filer (a principal whose binding has the role filer), unless the lane
  says `take-filed = true`: a filer may file work but not start it, so the feeder does not start
  it for them unless the deployment chooses so.

Entries are taken in rank order (smaller first), then oldest first.

**An entry whose id names an ended item is admitted under a fresh id.** An open entry whose id
is an item's that ended without merging (withdrawn, say) is admitted by the API as a new item
`<id>-vN`, the first such id no item or entry has (`sortyard.kernel.admission.fresh_id`). The
entry keeps its id, so an entry blocked by it waits on the new item and readies when it merges.

**A refusal is remembered, not retried every pass.** An admission the API refuses (4xx) is
recorded in `sortyard.backlog_admit_refusal` with the status, the API's reason and the entry's
`updated_at` at the time, and the feeder goes on to the next entry. Only an answer about the
entry is kept: a redirect (never followed: the token stays with the API), 5xx, or an answer
about the feeder's own token or binding (401, 403, 407, 429) ends that lane's pass and keeps
nothing. The entry is tried again once it changes (any write to it moves `updated_at`: an
edit, a rank move) or after `RETRY_AFTER` (a refusal can depend on more than the entry: a
blocker, a lane file). The table is where reports and the console read why an entry is not
being picked up. An API that does not answer ends that lane's pass the same way. One feeder
feeds a lane at a time (a session advisory lock per lane), and a lane whose pass fails does
not stop the others.

Where it sits: like `sortyard-red-main` (SY-DEC-014), outside the counted kernel packages, a
client of the API. It reads the database for counts and candidates, writes only its refusal
table, and issues itself a short-lived break-glass operator token for each fed lane's role
binding, naming the accountable human the feeder file gives (SY-DEC-028 (4).3).

Configuration (environment and mounted files). A required setting that is missing exits with
status 2 and names it, and so does a fed lane whose role binding could not admit its project's
entries (missing, not admin or operator, scoped elsewhere, its operator disabled): the pod
restarts, so its rollout fails where a person looks.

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
  take-filed = false               # optional: take entries a filer created too
  take-asks = false                # optional: take asks (runner ask) too; the project's table
                                   # must have a spec stage (SY-DEC-045), else admission refuses
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import pathlib
import signal
import sys
import threading
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from types import FrameType
from typing import Any

import psycopg

from sortyard.api import auth, handlers
from sortyard.kernel import admission, scheduler
from sortyard.kernel.admission import ASK_RUNNER, PLATFORM_RUNNER, entry_item
from sortyard.kernel.capabilities import Lane
from sortyard.kernel.states import merged_states
from sortyard.kernel.store import pins_ready
from sortyard.services import api as api_service
from sortyard.services.red_main import ApiError, KernelApi, OperatorTokens

log = logging.getLogger("sortyard.feeder")

#: How long a refusal stands for an entry that has not changed.
RETRY_AFTER: timedelta = handlers.REFUSAL_STANDS
#: The most entries one lane's pass looks at past its free slots (refusals included).
LOOK_AHEAD = 20
#: Answers about the feeder's own token or binding, not the entry: never kept as a refusal.
LANE_FAILURES = frozenset({401, 403, 407, 429})

# Two feeders (a pod replaced by hand while the old one runs) never feed one lane at once.
_LOCK = "SELECT pg_try_advisory_lock(hashtext(%s))"
_UNLOCK = "SELECT pg_advisory_unlock(hashtext(%s))"
# An entry created through the API by a principal whose binding in the workspace has the role
# filer (an outside agent that may file work but not start it).
_FILED = (
    " AND NOT EXISTS (SELECT 1 FROM sortyard.event AS ev JOIN sortyard.role_binding AS rb"
    "   ON rb.workspace_id = ev.workspace_id AND rb.role = 'filer'"
    "  AND rb.doc -> 'principal' = ev.doc -> 'actor'"
    " WHERE ev.workspace_id = e.workspace_id AND ev.object_kind = 'backlog_entry'"
    "   AND ev.object_id = e.id AND ev.transition = 'create')"
)


def _ready(pinned: bool, take_filed: bool) -> str:
    merged = "COALESCE(bs.merged_states, %(merged)s)" if pinned else "%(merged)s"
    spec_join = (
        " LEFT JOIN sortyard.item_spec AS bs"
        " ON (bs.workspace_id, bs.item_id) = (b.workspace_id, b.id)"
        if pinned
        else ""
    )
    return (
        "SELECT e.id, e.updated_at, e.spec FROM sortyard.backlog_entry AS e"
        " LEFT JOIN sortyard.backlog_admit_refusal AS r"
        "   ON (r.workspace_id, r.entry_id) = (e.workspace_id, e.id)"
        " WHERE e.workspace_id = %(ws)s AND e.project_id = %(project)s AND e.lane = %(lane)s"
        "   AND e.state = 'open' AND (e.spec ->> 'runner' = ANY(%(runners)s)"
        # One naming no runner is admitted on the lane's default (sy-runner-defaults-from-lane).
        "        OR (%(default_fed)s AND NOT " + admission.names_runner_sql("e.spec") + "))"
        "   AND NOT " + handlers.parked_sql("e.spec") + ""
        "   AND (r.entry_id IS NULL OR r.entry_updated_at <> e.updated_at"
        "        OR r.refused_at < now() - %(retry)s"
        "        OR NOT "
        + handlers.standing_refusal("r.reason", "e.spec")
        + ")"
        + ("" if take_filed else _FILED)
        + ""
        "   AND NOT EXISTS (SELECT 1 FROM unnest(e.blocked_by) AS blocker(id)"
        "                   WHERE NOT EXISTS (SELECT 1 FROM sortyard.item AS b" + spec_join + ""
        "                                     WHERE b.workspace_id = e.workspace_id"
        "                                       AND b.id = "
        + entry_item("e.workspace_id", "blocker.id")
        + ""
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
    #: Whether entries a filer created are taken too. A filer may file work but not start it,
    #: so by default the feeder does not start it for them either.
    take_filed: bool = False
    #: Whether asks (runner ask) are taken too: the lane's project runs a table with a spec stage
    #: (SY-DEC-045), which writes each one's spec of record before it is built.
    take_asks: bool = False


def fed_runners(fed: Fed) -> tuple[str, ...]:
    """The runners whose entries the feeder admits on `fed`'s lane: platform, and ask when the
    lane takes asks; each only when the lane's capability file runs it (the backlog's check,
    `sortyard.api.handlers.lane_runners`)."""
    wanted = (PLATFORM_RUNNER, *([ASK_RUNNER] if fed.take_asks else []))
    return tuple(runner for runner in wanted if runner in fed.lane.runners)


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
        optional = {"take-filed", "take-asks"}
        if not isinstance(entry, dict) or not set(keys) <= set(entry) <= {*keys, *optional}:
            raise ValueError(
                f"a fed lane has the keys {list(keys)} (and take-filed, take-asks): {entry!r}"
            )
        if not all(isinstance(entry[key], str) and entry[key] for key in keys):
            raise ValueError(f"a fed lane's keys are non-empty strings: {entry!r}")
        take_filed, take_asks = entry.get("take-filed", False), entry.get("take-asks", False)
        if not isinstance(take_filed, bool) or not isinstance(take_asks, bool):
            raise ValueError(f"take-filed and take-asks are true or false: {entry!r}")
        lane = lanes.get(entry["lane"])
        if lane is None:
            raise ValueError(f"no lane capability file for lane {entry['lane']!r}")
        if take_asks != (ASK_RUNNER in lane.runners):
            # The backlog accepts an ask on a lane by its file's `runners`; the feeder takes one
            # by `take-asks`. They agree, or an accepted ask would never be fed (or the reverse).
            raise ValueError(
                f"lane {lane.name!r}: take-asks = {str(take_asks).lower()} but its capability"
                f" file's runners are {list(lane.runners)}: list {ASK_RUNNER!r} there exactly"
                " when the feeder takes asks"
            )
        if any(f.lane.name == lane.name for f in fed):
            raise ValueError(f"lane {lane.name!r} is fed twice")
        fed.append(
            Fed(
                lane,
                entry["project"],
                entry["role-binding"],
                entry["on-behalf-of"],
                take_filed,
                take_asks,
            )
        )
    return fed


@dataclass(frozen=True)
class Admitted:
    lane: str
    entry: str
    status: int  # 201 admitted, or the refusal's status
    reason: str = ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is answered as it came: the token is never sent to where it points."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class BacklogApi(KernelApi):
    """The backlog operation the feeder calls (spec/openapi.json, admitBacklogEntry)."""

    def admit_entry(self, entry: str, runner: str) -> tuple[int, Any]:
        """201 admitted (200: it was already); anything else as answered, with the API's whole
        problem body (its `reasons` included). A redirect is not followed. `runner` is the one
        the feeder chose the entry by: the API refuses (409) an admission on any other."""
        request = urllib.request.Request(
            f"{self._base}/backlog/{urllib.parse.quote(entry, safe='')}/admit",
            data=json.dumps({"runner": runner}).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {self._token()}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with _OPENER.open(request, timeout=self._timeout) as reply:
                return reply.status, json.loads(reply.read() or b"null")
        except urllib.error.HTTPError as error:
            with error:
                try:
                    body = json.loads(error.read())
                except ValueError:
                    body = None
            return error.code, body
        except (OSError, ValueError) as error:
            raise ApiError(0, "POST", "/backlog/.../admit", type(error).__name__) from None


class Feeder:
    def __init__(
        self,
        connect: Callable[[], psycopg.Connection[Any]],
        workspace: str,
        apis: Mapping[str, BacklogApi],
        fed: Sequence[Fed],
    ) -> None:
        self.connect, self.workspace, self.apis, self.fed = connect, workspace, apis, fed

    def binding_problems(self) -> list[str]:
        """Why a fed lane's role binding could not admit the lane's entries (estate-gitops#389
        review): missing, not an admin or operator binding, scoped to another project or to
        none, or its operator disabled. A feeder whose binding cannot admit would feed nothing
        while its pod looks healthy."""
        with self.connect() as conn:
            found = (
                auth.admission_binding_problem(conn, self.workspace, fed.role_binding, fed.project)
                for fed in self.fed
            )
            return [problem for problem in found if problem is not None]

    def run_once(self) -> list[Admitted]:
        """One pass over every fed lane. A lane that fails (its token cannot be issued, the
        database is gone) is logged and the next lane is still fed."""
        done: list[Admitted] = []
        for lane in self.fed:
            try:
                done.extend(self.feed(lane))
            except (psycopg.Error, ValueError, OSError) as error:
                log.warning("lane %s: pass failed: %s", lane.lane.name, error)
        return done

    def feed(self, fed: Fed) -> list[Admitted]:
        key = f"sortyard-feeder:{fed.lane.name}"
        with self.connect() as conn:
            row = conn.execute(_LOCK, (key,)).fetchone()
            if not (row and row[0]):
                log.info("lane %s: another feeder is feeding it", fed.lane.name)
                return []
            try:
                return self._feed(conn, fed)
            finally:
                conn.execute(_UNLOCK, (key,))

    def _feed(self, conn: psycopg.Connection[Any], fed: Fed) -> list[Admitted]:
        values = {"ws": self.workspace, "lane": fed.lane.name, "project": fed.project}
        # The scheduler's own view (sortyard.kernel.scheduler): the slots no item that has not
        # ended holds, less the queued items already ready to take them. An item blocked by one
        # that has not merged holds no slot and takes none, so it does not stop the feeding.
        merged = merged_states()
        at = scheduler.cutoff(conn)  # one time for both reads, as the scheduler reads them
        free = scheduler.free_slots(conn, fed.lane, at) - len(
            scheduler.ranking(conn, fed.lane, merged, at)
        )
        if free <= 0:
            return []
        query = _ready(pins_ready(conn), fed.take_filed)
        params = {
            **values,
            "merged": merged,
            "runners": list(fed_runners(fed)),
            "default_fed": admission.lane_default(fed.lane) in fed_runners(fed),
            "retry": RETRY_AFTER,
            "limit": free + LOOK_AHEAD,
        }
        candidates = conn.execute(query, params).fetchall()
        done: list[Admitted] = []
        api = self.apis[fed.lane.name]
        for entry, updated, spec in candidates:
            if free <= 0:
                break
            # The runner it was chosen by: the one it names, else this feeder's view of the
            # lane's default. The API admits it on that runner only, so a lane file that changed
            # under this feeder (its default now local-agent, say) never starts work a person
            # takes: the API's view refuses it (sy-runner-defaults-from-lane).
            runner = admission.entry_runner(spec if isinstance(spec, dict) else {}, fed.lane)
            if runner is None or runner not in fed_runners(fed):
                continue
            try:
                status, reply = api.admit_entry(entry, runner)
            except ApiError as error:
                log.warning("lane %s: %s; trying again next pass", fed.lane.name, error)
                break
            if status in (200, 201):
                free -= 1
                done.append(Admitted(fed.lane.name, entry, status))
                log.info("lane %s: admitted %s", fed.lane.name, entry)
                continue
            if not 400 <= status < 500 or status in LANE_FAILURES:
                # Not about this entry (a redirect, the API down, the lane's own token or
                # binding refused, too many requests): nothing is kept, the next pass tries again.
                why = "lane %s: the API answered %d; trying again next pass"
                log.warning(why, fed.lane.name, status)
                break
            reason = _reason(reply)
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
    try:
        problems = feeder.binding_problems()
    except psycopg.Error as error:
        print(f"sortyard-feeder: the database: {error}", file=sys.stderr)
        return 2
    if problems:
        # Exit, so the pod restarts and its rollout fails where a person looks, rather than a
        # feeder that looks healthy and feeds nothing. Apply the lane's bootstrap file first.
        print("sortyard-feeder: a fed lane cannot admit: " + "; ".join(problems), file=sys.stderr)
        return 2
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
