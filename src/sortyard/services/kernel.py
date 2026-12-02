"""sortyard-kernel: the one service that takes an item from admitted to merged.

It runs two things on one engine connection (HARNESS-V3 section 6, phase 1):

- the **engine worker**, with the item workflow and every owner of the shipped state table
  registered (scheduler, capability-checker, need, executor, reviewer, ci-adapter,
  merge-adapter), the decision step on the decision policy, and the ledger recorder. A table
  owner with no function is refused at start, not found out by an item waiting in its state;
- the **observer loop** (`sortyard.kernel.observer`): every interval it reads the open stays
  from Postgres, asks each one's adapter whether the outside work is done, and sends the
  outcome with the stay's dispatch number.

The service keeps nothing in memory that matters. Stopped at any point and started again, the
engine resumes every workflow from its history and the observer reads the open stays, the gap
items and the lane slots back from Postgres.

Configuration, all from the environment and mounted files. Every setting marked required
must be present: the service exits with status 2 and names what is missing. There are no
optional credentials.

  SORTYARD_ENGINE_TARGET            required  host:port of the workflow engine
  SORTYARD_ENGINE_NAMESPACE                   the engine namespace (default "default")
  SORTYARD_DATABASE_HOST            required  Postgres, as for sortyard-api
  SORTYARD_DATABASE_PORT                      (default 5432)
  SORTYARD_DATABASE_NAME            required
  SORTYARD_DATABASE_USER            required
  SORTYARD_DATABASE_PASSWORD        required
  SORTYARD_LANES_DIR                required  directory of lane capability files (*.toml)
  SORTYARD_WORKER_CONFIG            required  the worker configuration file (TOML, below)
  SORTYARD_GITHUB_APP_ID            required  the GitHub App the lanes' tokens come from
  SORTYARD_GITHUB_APP_KEY_FILE      required  path of the App's private key (PEM)
  SORTYARD_GITHUB_APPS                        more Apps, each for the repositories it names
                                              (sortyard.services.github_apps); the rest use
                                              the App above
  SORTYARD_GITHUB_API_URL                     (default https://api.github.com)
  SORTYARD_JOBS_NAMESPACE           required  the namespace worker Jobs run in
  SORTYARD_KUBE_URL                           the Kubernetes API; unset, the pod's own service
  SORTYARD_KUBE_TOKEN_FILE                    account is used (in-cluster). Set, the token
  SORTYARD_KUBE_CA_FILE                       file is required and the CA file is for https.
  SORTYARD_DECISION_POLICY                    a decision policy file (default: the shipped one)
  SORTYARD_OBSERVER_INTERVAL_SECONDS          seconds between observer passes (default 15)

The worker configuration file says how workers run in this deployment
(`sortyard.lane.worker.WorkerConfig`):

  git-url = "https://github.com/{repository}.git"   # optional
  command = ["sortyard-worker"]                      # optional
  deadline = 7200                                    # optional, seconds; also ttl, token-age
  [agents]                                           # required: an argv for each
  build = ["agent", "--build"]
  fix = ["agent", "--fix"]
  review = ["agent", "--review"]
  [providers.codex]                                  # optional: a template per provider; its argv
  argv = ["codex", "-m", "{model}", "-c", "model_reasoning_effort={effort}"]  # replaces [agents]
  secrets = ["CODEX_API_KEY"]                        # for a stage on it; more secrets for the
  effort-flag = "-c"                                 # agent; an element with an unset {effort}
                                                     # goes, and effort-flag before it
  [secrets]                                          # optional: lane secret name -> Secret, key
  DEPLOY_TOKEN = { secret = "deploy", key = "token" }
  [services]                                         # optional: lane service name -> probe URL
  cluster-api = "https://cluster.example/healthz"

The runner-pool probe checks only that the cluster answers this service for Jobs in the
namespace; no port exists yet that exercises a named pool.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
import os
import pathlib
import signal
import ssl
import sys
import tomllib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import psycopg
import psycopg.conninfo

from sortyard.api.handlers import PROVIDER_DEFAULTS
from sortyard.engine import Engine, Registry
from sortyard.kernel import policy
from sortyard.kernel.capabilities import RUNNER_POOL, CapabilityError, Lane, Need
from sortyard.kernel.item import Owner, Payload
from sortyard.kernel.preflight import Probe, ProbeResult
from sortyard.lane.github import API, HttpGitHub
from sortyard.lane.jobs import Jobs, KubeJobs
from sortyard.lane.runtime import Runtime, build
from sortyard.lane.worker import EXECUTOR_OWNER, MODES, REVIEWER_OWNER, Stage, WorkerConfig
from sortyard.services.api import load_lanes
from sortyard.services.github_apps import App, Apps, apps_from

log = logging.getLogger("sortyard.kernel")

REQUIRED = (
    "SORTYARD_ENGINE_TARGET",
    "SORTYARD_DATABASE_HOST",
    "SORTYARD_DATABASE_NAME",
    "SORTYARD_DATABASE_USER",
    "SORTYARD_DATABASE_PASSWORD",
    "SORTYARD_LANES_DIR",
    "SORTYARD_WORKER_CONFIG",
    "SORTYARD_GITHUB_APP_ID",
    "SORTYARD_GITHUB_APP_KEY_FILE",
    "SORTYARD_JOBS_NAMESPACE",
)
_WORKER_KEYS = {
    "git-url",
    "command",
    "deadline",
    "ttl",
    "token-age",
    "agents",
    "secrets",
    "providers",
}
_WORKER_KEYS |= {"services"}


class SettingsError(Exception):
    """The service cannot start on its configuration. The message names what is wrong and
    never a value that could be a credential."""


@dataclass(frozen=True)
class Provider:
    """A provider's agent command template: `{model}` and `{effort}` in `argv` are replaced;
    an element that holds `{effort}` with none set goes, with `effort_flag` before it."""

    argv: Sequence[str]
    secrets: Sequence[str] = ()
    effort_flag: str = ""

    def __post_init__(self) -> None:
        if not self.argv:
            raise ValueError("a provider template has an empty argv")

    def render(self, model: str, effort: str | None) -> list[str]:
        out: list[str] = []
        for part in self.argv:
            if "{effort}" in part and not effort:
                if self.effort_flag and out and out[-1] == self.effort_flag:
                    out.pop()
            else:
                out.append(part.replace("{model}", model).replace("{effort}", effort or ""))
        return out


class NoCommand(Exception):
    """A stage has neither a provider template nor an `agents` command."""


_RECORDED = (  # the selection a stay was recorded with
    "SELECT detail #>> '{stage,0}', detail #>> '{stage,1}', detail #>> '{stage,2}'"
    " FROM sortyard.item_run WHERE workspace_id = %s AND item_id = %s AND dispatch = %s"
    " AND detail ? 'stage' ORDER BY sequence DESC LIMIT 1"
)
_STORED = (
    "SELECT provider, model, effort FROM sortyard.provider_config"
    " WHERE workspace_id = %s AND stage = %s"
)
Chosen = Callable[[str, str, str, int], tuple[str, str, str | None]]


def answering(owner: Owner) -> Owner:
    """The owner, answering a dispatch with no command at once with the reason as the outcome:
    a retry could not change it, and the stay records the reason rather than a timeout."""

    def launch(call: Payload) -> Any:
        try:
            return owner(call)
        except NoCommand as error:
            return {"outcome": str(error)}

    return launch


def stages_of(
    conninfo: str, config: WorkerConfig, providers: Mapping[str, Provider]
) -> tuple[Chosen, Callable[..., Stage]]:
    """What a dispatch runs on, for the record step (`chosen`: provider, model, effort) and
    the launch (`stages`: its provider template, else the `agents` command; `NoCommand` when it
    has neither)."""

    def chosen(tenant: str, mode: str, item: str, dispatch: int) -> tuple[str, str, str | None]:
        """The provider, model and effort of the dispatch: the stay's own record if it has one
        (the record step and the launch are separate steps and agree whatever changed
        between them), else the stored settings or the default."""
        with psycopg.connect(conninfo) as conn:
            for sql, args in (_RECORDED, (tenant, item, dispatch)), (_STORED, (tenant, mode)):
                if row := conn.execute(sql, args).fetchone():
                    return (row[0], row[1], row[2])
        return PROVIDER_DEFAULTS[mode]

    def stages(tenant: str, mode: str, item: str, dispatch: int) -> Stage:
        if not providers:
            return None
        provider, model, effort = chosen(tenant, mode, item, dispatch)
        if template := providers.get(provider):
            return template.render(model, effort), template.secrets
        if config.agents.get(mode):
            return None
        raise NoCommand(f"no kernel.worker.providers.{provider} template or agents.{mode} command")

    return chosen, stages


def worker_config(text: str) -> WorkerConfig:
    """The worker configuration from its TOML text."""
    try:
        raw = tomllib.loads(text)
        if set(raw) - _WORKER_KEYS:
            raise ValueError(f"unknown keys {sorted(set(raw) - _WORKER_KEYS)}")
        secrets = {
            name: (str(ref["secret"]), str(ref["key"]))
            for name, ref in dict(raw.get("secrets", {})).items()
        }
        options: dict[str, Any] = {
            key.replace("-", "_"): raw[key]
            for key in ("git-url", "command", "deadline", "ttl", "token-age")
            if key in raw
        }
        agents = {mode: list(argv) for mode, argv in dict(raw.get("agents", {})).items()}
        if not raw.get("providers") and (
            missing := {"build", "fix", "review"} - {m for m, a in agents.items() if a}
        ):
            raise ValueError(f"no agent command for {sorted(missing)}")
        return WorkerConfig(
            agents=agents,
            secrets=secrets,
            services={name: str(url) for name, url in dict(raw.get("services", {})).items()},
            **options,
        )
    except (ValueError, KeyError, TypeError) as error:
        raise SettingsError(f"SORTYARD_WORKER_CONFIG: {type(error).__name__}: {error}") from None


def providers_of(text: str) -> dict[str, Provider]:
    """The provider command templates of the worker configuration's TOML text."""
    try:
        return {
            name: Provider(
                [str(a) for a in p["argv"]],
                [str(x) for x in p.get("secrets", [])],
                str(p.get("effort-flag", "")),
            )
            for name, p in dict(tomllib.loads(text).get("providers", {})).items()
        }
    except (ValueError, KeyError, TypeError) as error:
        raise SettingsError(f"SORTYARD_WORKER_CONFIG: {type(error).__name__}: {error}") from None


@dataclass(frozen=True)
class Settings:
    engine_target: str
    engine_namespace: str
    conninfo: str = field(repr=False)  # holds the database password
    lanes: Mapping[str, Lane]
    worker: WorkerConfig
    github_app_id: str
    github_app_key: bytes = field(repr=False)
    github_apps: tuple[App, ...]
    github_api_url: str
    jobs_namespace: str
    kube_url: str | None
    kube_token_file: str | None
    kube_ca_file: str | None
    decisions: policy.Policy
    interval: float
    providers: Mapping[str, Provider] = field(default_factory=dict)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        missing = [name for name in REQUIRED if not env.get(name)]
        kube_url = env.get("SORTYARD_KUBE_URL") or None
        if kube_url and not env.get("SORTYARD_KUBE_TOKEN_FILE"):
            missing.append("SORTYARD_KUBE_TOKEN_FILE")
        if not kube_url and not env.get("KUBERNETES_SERVICE_HOST"):
            missing.append("SORTYARD_KUBE_URL (or run in a cluster)")
        if missing:
            raise SettingsError(f"missing required settings: {', '.join(missing)}")

        def read(name: str) -> bytes:
            try:
                return pathlib.Path(env[name]).read_bytes()
            except OSError as error:
                raise SettingsError(f"{name}: cannot read the file ({error.strerror})") from None

        worker_text = read("SORTYARD_WORKER_CONFIG").decode()
        try:
            lanes = load_lanes(env["SORTYARD_LANES_DIR"])
            decisions = (
                policy.load(read("SORTYARD_DECISION_POLICY").decode())
                if env.get("SORTYARD_DECISION_POLICY")
                else policy.shipped()
            )
            interval = float(env.get("SORTYARD_OBSERVER_INTERVAL_SECONDS", 15))
            port = int(env.get("SORTYARD_DATABASE_PORT", 5432))
            apps = apps_from(
                env.get("SORTYARD_GITHUB_APPS", ""), lambda at: pathlib.Path(at).read_bytes()
            )
        except (CapabilityError, ValueError, OSError) as error:
            raise SettingsError(str(error)) from None
        if not lanes:
            raise SettingsError("SORTYARD_LANES_DIR holds no lane capability file (*.toml)")
        if interval <= 0:
            raise SettingsError("SORTYARD_OBSERVER_INTERVAL_SECONDS must be above 0")
        return cls(
            engine_target=env["SORTYARD_ENGINE_TARGET"],
            engine_namespace=env.get("SORTYARD_ENGINE_NAMESPACE", "default"),
            conninfo=psycopg.conninfo.make_conninfo(
                host=env["SORTYARD_DATABASE_HOST"],
                port=port,
                dbname=env["SORTYARD_DATABASE_NAME"],
                user=env["SORTYARD_DATABASE_USER"],
                password=env["SORTYARD_DATABASE_PASSWORD"],
            ),
            lanes=lanes,
            worker=worker_config(worker_text),
            providers=providers_of(worker_text),
            github_app_id=env["SORTYARD_GITHUB_APP_ID"],
            github_app_key=read("SORTYARD_GITHUB_APP_KEY_FILE"),
            github_apps=apps,
            github_api_url=env.get("SORTYARD_GITHUB_API_URL", API),
            jobs_namespace=env["SORTYARD_JOBS_NAMESPACE"],
            kube_url=kube_url,
            kube_token_file=env.get("SORTYARD_KUBE_TOKEN_FILE") or None,
            kube_ca_file=env.get("SORTYARD_KUBE_CA_FILE") or None,
            decisions=decisions,
            interval=interval,
        )

    def jobs(self) -> Jobs:
        if self.kube_url is None:
            return KubeJobs.in_cluster(self.jobs_namespace)
        token_file = pathlib.Path(str(self.kube_token_file))
        context = (
            ssl.create_default_context(cafile=self.kube_ca_file) if self.kube_ca_file else None
        )
        return KubeJobs(
            self.kube_url,
            self.jobs_namespace,
            token=lambda: token_file.read_text().strip(),
            context=context,
        )


def runner_pool_probe(jobs: Jobs) -> Probe:
    """Passes when the cluster answers this service for Jobs in the lane's namespace. It does
    not exercise the named pool: nothing in the jobs port can yet."""

    def probe(need: Need, lane: Lane) -> ProbeResult:
        jobs.status("sy-runner-pool-probe")  # raises when the cluster refuses or is away
        return ProbeResult(
            True, f"the cluster answers for Jobs (pool {lane.runner_pool!r} is not exercised)"
        )

    return probe


def github_apps(settings: Settings) -> Apps[HttpGitHub]:
    """The GitHub port: each repository's calls as the App that serves it, else the default."""

    def app(app_id: str, key: bytes) -> HttpGitHub:
        return HttpGitHub(app_id, key, base_url=settings.github_api_url)

    try:
        default = app(settings.github_app_id, settings.github_app_key)
    except (ValueError, TypeError) as error:  # TypeError: a key that wants a password
        raise SettingsError(f"SORTYARD_GITHUB_APP_KEY_FILE: {error}") from None
    try:
        return Apps.build(default, settings.github_apps, app)
    except ValueError as error:
        raise SettingsError(str(error)) from None


def assemble(settings: Settings) -> Runtime:
    """Every owner of the shipped table on this deployment's database, GitHub Apps and
    cluster. Nothing is contacted here."""
    github = github_apps(settings)
    jobs = settings.jobs()
    chosen, stages = stages_of(settings.conninfo, settings.worker, settings.providers)
    runtime = build(
        connect=functools.partial(psycopg.connect, settings.conninfo),
        lanes=settings.lanes,
        github=github,
        jobs=jobs,
        config=dataclasses.replace(settings.worker, stages=stages),
        probes={RUNNER_POOL: runner_pool_probe(jobs)},
        policy=settings.decisions,
    )

    def record(transition: Payload) -> None:
        """The record of a stay of worker work holds its provider selection, and names the
        provider and model when the Job runs on a template."""
        detail, mode = dict(transition["detail"]), MODES.get(str(transition["state"]))
        if mode and settings.providers:
            who = str(transition["tenant"]), mode, str(transition["item"])
            provider, model, effort = chosen(*who, int(transition["dispatch"]))
            detail["stage"] = [provider, model, effort]
            if provider in settings.providers:
                detail |= {"provider": provider, "model": model}
        runtime.record({**transition, "detail": detail})

    owners = {name: answering(runtime.owners[name]) for name in (EXECUTOR_OWNER, REVIEWER_OWNER)}
    return dataclasses.replace(runtime, record=record, owners={**runtime.owners, **owners})


async def serve(
    settings: Settings,
    *,
    stop: asyncio.Event | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> int:
    """Run the worker and the observer loop until `stop` is set (0) or one of them ends (1)."""
    runtime = assemble(settings)
    registry = Registry()
    runtime.register(registry)  # refuses a table owner with no function
    engine = await Engine.connect(settings.engine_target, namespace=settings.engine_namespace)
    stop = stop or asyncio.Event()
    tasks: list[asyncio.Task[Any]] = [
        asyncio.create_task(engine.run_worker(registry), name="worker"),
        asyncio.create_task(
            runtime.observer(engine).run(settings.interval, sleep), name="observer"
        ),
    ]
    stopping: asyncio.Task[Any] = asyncio.create_task(stop.wait())
    log.info("sortyard-kernel serving lanes %s", sorted(settings.lanes))
    try:
        await asyncio.wait([*tasks, stopping], return_when=asyncio.FIRST_COMPLETED)
        ended = [task for task in tasks if task.done()]
        for task in ended:
            log.error("%s ended: %r", task.get_name(), task.exception())
        return 1 if ended else 0
    finally:
        for task in (*tasks, stopping):
            task.cancel()
        await asyncio.gather(*tasks, stopping, return_exceptions=True)


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        settings = Settings.from_env(env)
        assemble(settings)  # a key that cannot be loaded is a setting that is wrong
    except SettingsError as error:
        print(f"sortyard-kernel: {error}", file=sys.stderr)
        return 2

    async def run() -> int:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stop.set)
        return await serve(settings, stop=stop)

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
