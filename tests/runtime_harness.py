"""Shared pieces of the lane runtime tests: one world the kernel service runs in.

Everything of ours is real: the kernel service is built from its environment settings
(`sortyard.services.kernel`), the API service admits items over HTTP, the engine is the engine's
own development server, the ledger is a fresh migrated Postgres. The outside is the two strict
fakes, each over real HTTP and held to its provider's published schema: GitHub
(`tests/fake_github.py`) and the Kubernetes API (`tests/fake_jobs.py`).

`World.turn` plays what the outside does between two looks of the observer, and nothing else:

- the cluster runs the pod of every Job that can start, with the real `sortyard-worker` entry
  point against a git remote on disk and a scripted agent (`tests/worker_harness.py`),
  keeps what each container prints, as it prints it (its log), and keeps the termination
  message;
- GitHub's hosting side shows what was pushed (the branch head on disk becomes the branch head
  the fake's API serves);
- CI reports the check `test` on the head of every open pull request.

A test may hold any of these back (`held`, `ci_held`) to keep an item mid-build or mid-check.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import json
import os
import pathlib
import re
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import psycopg
import psycopg.conninfo
from psycopg.types.json import Jsonb

from sortyard import definitions
from sortyard.api import handlers
from sortyard.engine import Engine
from sortyard.engine.blocking import BlockingEngine
from sortyard.engine.testing import local_engine
from sortyard.kernel import command_ref
from sortyard.kernel.item import MERGE_GATE, merge_gate_routes, start_item, started_run
from sortyard.kernel.states import StateTable, to_record
from sortyard.kernel.store import Items
from sortyard.lane.github import branch_of
from sortyard.lane.jobs import BRIEF_KEY, TOKEN_KEY, result_line
from sortyard.lane.worker import START_KEY_ENV
from sortyard.services import kernel
from sortyard.services.api import load_lanes
from tests.api_harness import WS, Api, Response, running_api
from tests.fake_github import APP_ID, KEY, PEM, FakeGitHub, FakeRepo, serving
from tests.fake_jobs import FakeCluster
from tests.verify_table import verify_table_text
from tests.worker_harness import (
    DIGEST,
    agent_command,
    make_remote,
    remote_head,
    run_command_job,
    run_worker,
)

REPO = "walwarden/app"
OTHER_REPO = "walwarden/infra"  # declared by the lane; not on GitHub until a test puts it there
CHECK = "test"
DEADLINE = 240.0
LANE = f"""
version = 1
lane = "walwarden"
resolver = "platform"
runner-pool = "walwarden-runners"
slots = 2

[images]
worker = "registry.test/walwarden/worker@{DIGEST}"
ci = "registry.test/walwarden/ci@{DIGEST}"

[[repositories]]
name = "{REPO}"
checks = ["{CHECK}"]

[[repositories]]
name = "{OTHER_REPO}"
workflow-files = true

[[secrets]]
name = "MODEL_API_KEY"

[[services]]
name = "cluster-api"
"""


def spec(outcome: str = "the widget counts to ten") -> dict[str, Any]:
    return {
        "runner": "local-agent",
        "outcome": outcome,
        "acceptance": [{"test": "tests/test_widget.py", "name": "the widget counts to ten"}],
    }


# The verify-round table as a fresh adoption has it (sy-review-failure-route-legacy-merge, R9):
# at rules level 9 every merge-adapter state's next takes `unreviewed`, so the merge is bound to
# the head a review approved. The historical fixture (tests/item_states_verify.toml) is kept
# byte for byte; it is still the workflow's input where a test passes it as a pinned table.
_MERGING_NEXT = 'next = { merged = "merged", conflict = "fixing", moved = "checking" }\n'
assert verify_table_text().count(_MERGING_NEXT) == 1
VERIFY_TABLE = verify_table_text().replace(
    _MERGING_NEXT,
    'next = { merged = "merged", conflict = "fixing", moved = "checking", '
    'unreviewed = "reviewing" }\n',
)


@dataclass
class World:
    api: Api
    engine: Engine
    target: str
    fake: FakeGitHub
    repo: FakeRepo
    cluster: FakeCluster
    root: pathlib.Path
    bare: pathlib.Path
    env: dict[str, str]
    # Items (or "item:mode") whose Jobs the cluster does not run yet, and whether CI is not
    # reporting yet.
    held: set[str] = field(default_factory=set)
    ci_held: bool = False
    # Items whose heads fail the check until the item's fix Job reports `fixed`, and items whose
    # every head does. A red that only a pushed fix clears: a branch updated from its base, or a
    # fix Job that answered no-change or failed, leaves it red, as the item's own code is what
    # fails (SORTYARD-269).
    red_once: set[str] = field(default_factory=set)
    red_always: set[str] = field(default_factory=set)
    # The jobs (name, conclusion, log) CI's run reports beside the failed check on a red head of
    # an item, by item: its shards, say (sy-fix-brief-carries-ci-failures).
    red_jobs: dict[str, list[tuple[str, str, bytes]]] = field(default_factory=dict)
    ran: list[dict[str, Any]] = field(default_factory=list)  # the brief of every Job run
    # The API's credential store is on the Jobs' cluster (`world(stored=True)`): its credential
    # Secrets are read there, by the API writing them and by the kernel's credential pool,
    # which reads a stored credential to tell a retired format and drops the value at once
    # (sortyard.services.credential_pool, SY-DEC-031; tests/test_lane_worker.py).
    stored: bool = False
    # What a Job's pod leaves of its run, as the test has it (the agent's code rewrote its
    # termination log, push was killed before it wrote, say): given the brief, push's message,
    # its exit status and the other containers' messages, the ones the pod ends with.
    ends: Any = None
    # Command items whose Job ends by its own deadline (its condition says so).
    overdue: set[str] = field(default_factory=set)
    # Command items whose pod is lost before it reports.
    lost: set[str] = field(default_factory=set)
    # Command items whose pod is deleted while its command runs, each once this says so.
    deleted: dict[str, Callable[[], bool]] = field(default_factory=dict)

    def connect(self) -> psycopg.Connection[Any]:
        return psycopg.connect(self.api.conninfo)

    def settings(self) -> kernel.Settings:
        """The service's settings, read from the environment as a new process would."""
        return kernel.Settings.from_env(self.env)

    def admit(self, item: str, role: str = "operator", **more: Any) -> Response:
        body = {
            "id": item,
            "project_id": "proj-a",
            "title": f"Item {item}",
            "lane": "walwarden",
            "repository": REPO,
            "spec": spec(),
            **more,
        }
        return self.api.ws("POST", "/items", role, body)

    def branch(self, item: str) -> str:
        """The item's branch: its admission's own (`branch_of(item, admission)`)."""
        return branch_of(item, Items(self.connect).spec(WS, item).admission)

    def states(self) -> dict[str, str | None]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, state FROM sortyard.item WHERE workspace_id = %s AND id <> 'item-1'",
                (WS,),
            ).fetchall()
        return dict(rows)

    def timeline(self, item: str) -> list[dict[str, Any]]:
        reply = self.api.ws("GET", f"/items/{item}/timeline", "viewer")
        assert reply.status == 200, reply.body
        events: list[dict[str, Any]] = reply.body["items"]
        return events

    def path(self, item: str) -> list[str]:
        """The states the item entered, in order (its admission's `admit` Event enters none, nor
        does a command Job's `report`)."""
        return [
            event["transition"]["to"]
            for event in self.timeline(item)
            if event["transition"]["name"] not in ("admit", "report")
        ]

    def _printed(self, job: str, step: str, line: str) -> None:
        """A container of the Job's pod printed `line`: the kubelet keeps it."""
        with contextlib.suppress(KeyError, StopIteration):  # deleted while its pod ran
            self.cluster.write(job, step, line)

    def _job_ended(self, name: str) -> bool:
        return bool(self.cluster.get("job", name)["status"].get("conditions"))

    async def turn(self) -> None:
        """What the cluster, GitHub's hosting side and CI do between two looks."""
        for name in self.cluster.names("job"):
            try:
                if self._job_ended(name) or self.cluster.unstartable(name):
                    continue  # ended, or its brief or its token is not there yet
                brief = json.loads(self.cluster.get("configmap", name)["data"][BRIEF_KEY])
                token = self.cluster.secret_value(name, TOKEN_KEY)
                start_key = next(
                    (
                        str(variable.get("value"))
                        for variable in self.cluster.get("job", name)["spec"]["template"]["spec"][
                            "initContainers"
                        ][0].get("env")
                        or ()
                        if variable["name"] == START_KEY_ENV
                    ),
                    None,
                )
            except (KeyError, StopIteration):
                continue  # deleted meanwhile: a later dispatch of the item replaced it
            if {brief["item"], f"{brief['item']}:{brief['mode']}"} & self.held:
                continue
            if brief["mode"] == "command":  # sy-command-runs: no agent, and no work branch
                status, text = await asyncio.to_thread(
                    run_command_job,
                    self.root / "jobs" / name,
                    brief,
                    self.cluster.get("job", name),
                    self.cluster.secret_value,
                    token,
                    forward=functools.partial(self._printed, name),
                    lost=brief["item"] in self.lost,
                    deleted=self.deleted.get(brief["item"]),
                )
                self.ran.append(brief)
                code = self.root / "jobs" / name / "agent-exit"
                cloned = {"clone": (self.root / "jobs" / name / "clone-result.json").read_text()}
                if code.exists():
                    exits = {"agent": int(code.read_text())}
                    self.cluster.finish(name, text, status, exits=exits, messages=cloned)
                else:  # `clone` failed: no other container started
                    never = ("agent", "push")
                    self.cluster.finish(
                        name, "", 0, exits={"clone": status}, messages=cloned, waiting=never
                    )
                if brief["item"] in self.overdue:
                    failed = {"type": "Failed", "status": "True", "reason": "DeadlineExceeded"}
                    status_of = self.cluster.objects[("job", name)]["status"]
                    status_of.update({"failed": 1, "conditions": [failed]})
                continue
            status, text = await asyncio.to_thread(
                run_worker,
                self.root / "jobs" / name,
                brief,
                token,
                forward=functools.partial(self._printed, name),
                stats=True,
                start_key=start_key,
            )
            self.ran.append(brief)
            if (
                brief["mode"] == "fix"
                and status == 0
                and json.loads(result_line(text))["outcome"] == "fixed"
            ):
                self.red_once.discard(brief["item"])  # only a pushed repair clears the red
            head = remote_head(self.bare, brief["branch"])
            if head is not None and self.repo.refs.get(f"refs/heads/{brief['branch']}") != head:
                self.fake.push(self.repo, brief["branch"], sha=head)
            with contextlib.suppress(KeyError):  # deleted while its pod ran
                said = self.root / "jobs" / name / "agent-result.json"
                agent = {"agent": said.read_text()} if said.exists() else {}
                seen = self.root / "jobs" / name / "witness-result.json"
                if seen.exists():  # the witness's message: the sealed start record, or none
                    agent["witness"] = seen.read_text()
                if self.ends is not None:
                    text, status, agent = self.ends(brief, text, status, agent)
                self.cluster.finish(name, text, status, messages=agent)
        if self.ci_held:
            return
        for pull in self.repo.pulls:
            # GitHub starts no pull_request workflow for a pull request in conflict with its base.
            if pull.open and not pull.conflict and not self.repo.runs.get(pull.head):
                # The item's id: the branch's name less `sy/` and its `@a<admission>` (or a
                # legacy `sortyard/<item>`).
                item = re.sub(r"@a[0-9]+$", "", pull.branch.removeprefix("sy/"))
                item = item.removeprefix("sortyard/")
                failing = item in self.red_once or item in self.red_always
                jobs = self.red_jobs.get(item, []) if failing else []
                run = 700 + len(self.repo.runs) if jobs else None  # one workflow run, its jobs
                for name, conclusion, log in jobs:
                    self.fake.check(
                        self.repo,
                        pull.head,
                        name,
                        conclusion,
                        log=log,
                        again=True,
                        workflow_run=run,
                    )
                gate = b"pytest: failure\n" if jobs else None  # an aggregate job's log
                self.fake.check(
                    self.repo,
                    pull.head,
                    CHECK,
                    "failure" if failing else "success",
                    log=gate,
                    workflow_run=run,
                )

    def verify(self) -> None:
        """Both fakes stayed inside their published contracts, no Secret's data was read but a
        Job's own per-job secret (its tokens, to revoke them), and no token GitHub minted is in
        the ledger."""
        self.fake.verify()
        assert self.cluster.violations == []
        if not self.stored:
            assert self.cluster.foreign_secret_reads == 0
            assert self.cluster.secret_data_answers == 0
        with self.connect() as conn:
            row = conn.execute("SELECT coalesce(json_agg(doc), '[]')::text FROM sortyard.event")
            ledger = str(row.fetchone())
        assert all(token not in ledger for token in self.fake.minted())


def _actions_operational(url: str = "", timeout: float = 0.0) -> bool | None:
    """GitHub Actions is up: the real status page is not asked, or a test would fail with it."""
    return False


setattr(kernel, "github_actions_outage", _actions_operational)  # noqa: B010 (not an exported name)


class Service:
    """The kernel service as its console script runs it (`kernel.serve`), in this process.

    Its observer loop is paced by the test instead of a timer: the loop's sleep returns when
    `run_pass` says so, so a test decides when the service looks. `kill` stops the worker and
    the observer where they stand; a new `Service` shares nothing with the one before it but
    the database and the engine server.
    """

    def __init__(self, world: World) -> None:
        self._passes = self._collected = 0
        self._go, self._collect = asyncio.Event(), asyncio.Event()
        self._task = asyncio.create_task(
            kernel.serve(world.settings(), sleep=self._sleep, collect_sleep=self._collect_sleep)
        )

    async def _collect_sleep(self, interval: float) -> None:
        self._collected += 1
        self._collect.clear()
        await self._collect.wait()

    async def collect_pass(self) -> None:
        """Let the log collector's loop pass once more (I123), and wait for that pass to end."""
        wanted = self._collected + 1
        self._collect.set()
        while self._collected < wanted:
            assert not self._task.done(), self._task
            await asyncio.sleep(0.01)

    async def _sleep(self, interval: float) -> None:
        self._passes += 1
        self._go.clear()
        await self._go.wait()

    async def run_pass(self) -> None:
        """Let the observer loop pass once more, and wait for that pass to end."""
        wanted = self._passes + 1
        self._go.set()
        while self._passes < wanted:
            assert not self._task.done(), self._task
            await asyncio.sleep(0.01)

    async def kill(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


async def drive(
    world: World, service: Service, done: Callable[[], bool], what: str, deadline: float = DEADLINE
) -> None:
    """Passes of the observer and turns of the outside world until `done`."""
    loop = asyncio.get_running_loop()
    until = loop.time() + deadline
    while not done():
        assert loop.time() < until, f"timed out waiting for {what}; states: {world.states()}"
        await service.run_pass()
        await world.turn()


def _before_rounds(conninfo: str, tenant: str, item: str, table: StateTable) -> StateTable:
    """What an item admitted before fix rounds were counted runs on: `table`, as admission made
    it, with the reviews as the version its pin names has them. The pin is corrected to it, once,
    as to any run that started before its pin (`legacy_start`, migration 0054)."""
    kind, key = definitions.STATE_TABLE, (tenant, item)
    with psycopg.connect(conninfo) as conn:
        pin = "SELECT definitions FROM sortyard.item_pin WHERE workspace_id = %s AND item_id = %s"
        row = conn.execute(pin, key).fetchone()
        ref = row[0][kind] if row is not None else {}
        if not isinstance(ref.get("version"), int):
            return table  # the shipped table, which counts them
        named = definitions.version(conn, tenant, kind, ref["version"], ref["project_id"])
        assert named is not None
        had = definitions.table_of(named).states
        if named.follow or any(state.fix_rounds for state in had.values()):
            return table
        made = {
            name: dataclasses.replace(state, next=had[name].next, fix_rounds=None)
            if state.fix_rounds
            else state
            for name, state in table.states.items()
        }
        table = dataclasses.replace(table, states=made)
        conn.execute(
            "UPDATE sortyard.item_pin SET table_record = %s, legacy_start = true"
            " WHERE workspace_id = %s AND item_id = %s AND NOT legacy_start",
            (Jsonb(to_record(table)), *key),
        )
    return table


@asynccontextmanager
async def world(
    tmp_path: pathlib.Path,
    adopted: str | None = VERIFY_TABLE,
    actions: Mapping[str, str] | None = None,
    stored: bool = False,
    doctrine: str = "",
    more_lanes: Mapping[str, str] | None = None,
    lost_starts: int = 0,
) -> AsyncIterator[World]:
    """A running world. Its workspace adopts `adopted` as its state table through the
    registry, as a deployment would: the verify-round table these tests were written for
    (tests/verify_table.py) unless a test asks for the shipped default (None). With `stored`,
    Jobs run in the cluster the API's credential store writes to (as the chart has it: the
    credential Secrets in the worker namespace), so the kernel's Jobs run on the stored
    credentials the API was given (SY-DEC-031); without it the two are separate fakes.
    An item admitted on an `adopted` table with no fix-rounds is one under way since before they
    were counted (sy-two-rounds-then-out): once admitted, its pin and its run are put back to the
    reviews that table has (`_before_rounds`). A new item's would get them.
    `lost_starts`: the engine takes this many first starts and the API gets no answer to them (a
    timeout); the API then reads a start back from the engine, as a deployed one does."""
    bare = make_remote(tmp_path)
    fake = FakeGitHub(APP_ID, KEY.public_key())
    lanes = tmp_path / "lanes"
    lanes.mkdir()
    (lanes / "walwarden.toml").write_text(LANE)
    for name, text in (more_lanes or {}).items():  # more lane files, by file name
        (lanes / f"{name}.toml").write_text(text)
    (tmp_path / "app.pem").write_bytes(PEM)
    async with local_engine() as local:
        blocking = BlockingEngine(local.target)

        to_lose = [lost_starts]

        under_way = adopted is not None and "\nfix-rounds" not in adopted

        def start(tenant: str, item: str, risk_tier: str, table: StateTable) -> None:
            if under_way:
                table = _before_rounds(conninfo[0], tenant, item, table)
            blocking.call(
                lambda e: start_item(e, item, tenant=tenant, risk_tier=risk_tier, table=table)
            )
            if to_lose[0]:
                to_lose[0] -= 1
                raise TimeoutError("the engine took the start and its answer was lost")

        # As the API service builds it (sortyard.services.api): with a connection of its own,
        # so a new item's pin is kept before its start.
        conninfo: list[str] = []
        door = handlers.Kernel(
            load_lanes(str(lanes)),
            start,
            lambda: psycopg.connect(conninfo[0]),
            resolve_ref=lambda repository, ref: blocking.call(
                lambda e: command_ref.ask(e, repository, ref)
            ),
        )
        if lost_starts:
            door = dataclasses.replace(
                door,
                markers=lambda: {MERGE_GATE: merge_gate_routes()},
                started=lambda tenant, item: blocking.call(
                    lambda e: started_run(e, item, tenant=tenant)
                ),
            )
        apis = running_api(signal_item=blocking.signal, kernel=door)
        api = next(apis)
        conninfo.append(api.conninfo)
        try:
            if adopted is not None:
                body = {"text": adopted, "reason": "the table these tests run on"}
                reply = api.ws("POST", "/definitions/state-table/versions", "operator", body)
                assert reply.status == 201, reply.body
            assert api.cluster is not None
            jobs_cluster: contextlib.AbstractContextManager[FakeCluster] = (
                contextlib.nullcontext(api.cluster) if stored else FakeCluster()
            )
            with serving(fake) as github_url, jobs_cluster as cluster:
                repo = fake.repo(REPO)
                fake.protect(repo, "main", [CHECK])
                cluster.add_secret("model-api-key", {"MODEL_API_KEY": "the-lane-secret-value"})
                (tmp_path / "kube-token").write_text(cluster.token + "\n")
                acts = {
                    "build": "commit:fix.txt",
                    "fix": "fix-or-stuck:repair.txt",
                    "review": "review",
                    **(actions or {}),
                }
                agents = {mode: agent_command(tmp_path, act, mode) for mode, act in acts.items()}
                # A draft or delivery review Job is made only by its provider template's one
                # model credential binding (R1), never by a per-mode command: with either mode
                # scripted, the codex template (their default provider) runs each stage's
                # scripted agent, bound to the Codex login alone.
                template = ""
                if {"draft", "delivery-review"} & set(acts):
                    cluster.add_secret("codex-auth-json", {"CODEX_AUTH_JSON": "codex-login"})
                    for mode, act in acts.items():
                        (tmp_path / f"{mode}.action").write_text(act)
                    script = agent_command(tmp_path, "", "x")[1]
                    run = 'exec "$1" "$2" "$3/$0.json" "$(cat "$3/$0.action")"'
                    argv = ["sh", "-c", run, "{stage}", sys.executable, script, str(tmp_path)]
                    template = (
                        f"[providers.codex]\nargv = {json.dumps(argv)}\n"
                        'secrets = ["CODEX_AUTH_JSON"]\n'
                    )
                (tmp_path / "worker.toml").write_text(
                    f'git-url = "{tmp_path.as_uri()}/{{repository}}.git"\n'
                    + 'own-secrets = ["sortyard-app"]\n'
                    + (f"doctrine = {json.dumps(doctrine)}\n" if doctrine else "")
                    + f'[services]\ncluster-api = "{cluster.url}/healthz"\n'
                    "[agents]\n"
                    + "".join(f"{mode} = {json.dumps(argv)}\n" for mode, argv in agents.items())
                    + template
                )
                database = psycopg.conninfo.conninfo_to_dict(api.conninfo)
                env = {
                    "SORTYARD_ENGINE_TARGET": local.target,
                    # The test Postgres, as tests/pg.py reaches it.
                    "SORTYARD_DATABASE_HOST": os.environ["PGHOST"],
                    "SORTYARD_DATABASE_PORT": os.environ.get("PGPORT", "5432"),
                    "SORTYARD_DATABASE_USER": os.environ["PGUSER"],
                    "SORTYARD_DATABASE_PASSWORD": os.environ["PGPASSWORD"],
                    "SORTYARD_DATABASE_NAME": str(database["dbname"]),
                    "SORTYARD_LANES_DIR": str(lanes),
                    "SORTYARD_WORKER_CONFIG": str(tmp_path / "worker.toml"),
                    "SORTYARD_GITHUB_APP_ID": APP_ID,
                    "SORTYARD_GITHUB_APP_KEY_FILE": str(tmp_path / "app.pem"),
                    "SORTYARD_GITHUB_API_URL": github_url,
                    "SORTYARD_JOBS_NAMESPACE": cluster.namespace,
                    "SORTYARD_KUBE_URL": cluster.url,
                    "SORTYARD_KUBE_TOKEN_FILE": str(tmp_path / "kube-token"),
                }
                made = World(
                    api, local.engine, local.target, fake, repo, cluster, tmp_path, bare, env
                )
                made.stored = stored
                yield made
                made.verify()
        finally:
            blocking.close()
            next(apis, None)  # lets the API harness stop its server and drop its database
