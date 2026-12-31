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
  SORTYARD_CONSOLE_URL                        the origin people open the console at; the comment
                                              of an item's reviews on its pull request links to
                                              it (sortyard.services.review_comment). Default
                                              http://127.0.0.1:8080, the port-forward of
                                              docs/install.md
  SORTYARD_JOBS_NAMESPACE           required  the namespace worker Jobs run in
  SORTYARD_KUBE_URL                           the Kubernetes API; unset, the pod's own service
  SORTYARD_KUBE_TOKEN_FILE                    account is used (in-cluster). Set, the token
  SORTYARD_KUBE_CA_FILE                       file is required and the CA file is for https.
  SORTYARD_DECISION_POLICY                    a decision policy file (default: the shipped one)
  SORTYARD_OBSERVER_INTERVAL_SECONDS          seconds between observer passes (default 15)
  OTEL_EXPORTER_OTLP_ENDPOINT                 an OTLP/HTTP collector (SigNoz): each item's
                                              trace goes to <it>/v1/traces (sortyard.telemetry;
                                              chart observability.otlpEndpoint), its metrics
                                              to <it>/v1/metrics. Unset: none
  OTEL_EXPORTER_OTLP_TRACES_ENDPOINT          the traces URL in full, instead
  OTEL_EXPORTER_OTLP_METRICS_ENDPOINT         the metrics URL in full, instead
  OTEL_EXPORTER_OTLP_HEADERS                  headers sent with each export (k=v,k=v)
  SORTYARD_OTLP_PROXY                         an HTTP proxy the exports alone go through (chart
                                              observability.otlpProxy)

The worker configuration file says how workers run in this deployment
(`sortyard.lane.worker.WorkerConfig`):

  git-url = "https://github.com/{repository}.git"   # optional
  command = ["sortyard-worker"]                      # optional
  deadline = 7200                                    # optional, seconds; also ttl, token-age
  own-secrets = ["sortyard-app", "postgres"]         # the Secrets Sortyard runs on (the chart
                                                     # lists them): never given to a command
  [agents]                                           # required: an argv for each
  build = ["agent", "--build"]
  fix = ["agent", "--fix"]
  review = ["agent", "--review"]
  [providers.codex]                                  # optional: a template per provider, run by
  argv = ["codex", "-m", "{model}", "-c", "effort={effort}"]  # a stage configured on it; then
  secrets = ["CODEX_API_KEY"]                        # [agents] may be empty. Secrets: more names
  effort-flag = "-c"                                 # for the agent; the flag goes with {effort}
  credentials = ["byos/codex", "byok/openai"]        # optional: stored credential kinds it runs
  credential-paths = { "byos/codex" = "/home/worker/.codex/auth.json" }  # on, in order (a file
                                                     # kind is mounted there; SY-DEC-031)
  [secrets]                                          # optional: lane secret name -> Secret, key
  DEPLOY_TOKEN = { secret = "deploy", key = "token" }
  [services]                                         # optional: lane service name -> probe URL
  cluster-api = "https://cluster.example/healthz"
  [lessons]                                          # optional: approved Fidemra Team Memory
  url = "https://fidemra.example"                    # lessons in build, fix and review briefs
  team = "noncelogic"                                # (sy-brief-fidemra-lessons); the token is
  secret = { secret = "fidemra", key = "token" }     # SORTYARD_FIDEMRA_TOKEN, read from this
  projects = { sortyard = "sortyard" }               # Secret by the kernel alone, never a Job.
  budgets = { build = 4000, fix = 2000 }             # Characters per mode; none: no lessons.

The runner-pool probe checks only that the cluster answers this service for Jobs in the
namespace; no port exists yet that exercises a named pool.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import logging
import os
import pathlib
import re
import signal
import ssl
import sys
import tomllib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import psycopg
import psycopg.conninfo

from sortyard import credential_precedence, definitions, layers, redaction, telemetry
from sortyard import providers as harnesses
from sortyard.api.handlers import PROVIDER_DEFAULTS
from sortyard.engine import Engine, Registry
from sortyard.kernel import policy
from sortyard.kernel.capabilities import RUNNER_POOL, CapabilityError, Lane, Need
from sortyard.kernel.preflight import Probe, ProbeResult
from sortyard.kernel.store import pins_ready
from sortyard.lane.github import API
from sortyard.lane.jobs import Jobs, KubeJobs
from sortyard.lane.runtime import Runtime, build
from sortyard.lane.worker import Lessons, Provider, WorkerConfig, runs_on_declared
from sortyard.memory.fidemra import Fidemra
from sortyard.secrets import revision
from sortyard.secrets.kubernetes import KubernetesCredentialStore
from sortyard.secrets.revision import Slots
from sortyard.secrets.slots import KINDS
from sortyard.secrets.store import CredentialStoreError
from sortyard.services import sign_in_launcher
from sortyard.services.api import load_lanes
from sortyard.services.check_output import CheckOutput
from sortyard.services.ci_status import github_actions_outage
from sortyard.services.credential_pool import StoreCredentialPool
from sortyard.services.findings_filed import FindingFiler, source_finding, web_of
from sortyard.services.flake_registry import StoredFlakes
from sortyard.services.github_apps import App, Apps, apps_from
from sortyard.services.review_comment import ReviewCommenter

log = logging.getLogger("sortyard.kernel")
SERVICE = "sortyard-kernel"  # the service.name of its spans
#: Where the console is on an install that names no address: the port-forward of docs/install.md.
CONSOLE_URL = "http://127.0.0.1:8080"

# Seconds one request of the log collector to the cluster may take (I123).
LOG_TIMEOUT = 5.0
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
    "doctrine",
}
_WORKER_KEYS |= {"services", "lessons", "own-secrets"}
_LESSONS_KEYS = {"url", "team", "secret", "projects", "budgets"}
_LESSON_MODES = ("build", "fix", "review")
# The variable the kernel's container gets the Fidemra memory:read token in (chart: from the
# Secret `[lessons] secret` names, on the kernel only).
FIDEMRA_TOKEN = "SORTYARD_FIDEMRA_TOKEN"
# The runner doctrine's text is put in every brief (a ConfigMap holds a brief: 1 MiB at most):
# bounded by the bytes it takes there, escaped as JSON, not by its characters.
DOCTRINE_LIMIT = 32_000


class SettingsError(Exception):
    """The service cannot start on its configuration. The message names what is wrong and
    never a value that could be a credential."""


def lessons_config(raw: Any) -> Lessons:
    """The `[lessons]` table: where the approved lessons are read and how many characters of
    them each mode's brief carries. A budget is a positive whole number (a TOML integer); the
    lookup is bound once the token is read (`Settings.from_env`)."""
    if not isinstance(raw, dict) or set(raw) - _LESSONS_KEYS:
        raise ValueError(f"lessons: a table of {sorted(_LESSONS_KEYS)}")
    url, team = raw.get("url"), raw.get("team")
    if not isinstance(url, str) or not re.fullmatch(r"https?://[^\s@]+", url):
        raise ValueError("lessons.url is an http(s) URL with no user information")
    if not isinstance(team, str) or not team:
        raise ValueError("lessons.team is the team's slug")
    secret = raw.get("secret")
    if not isinstance(secret, dict) or not all(
        isinstance(secret.get(k), str) and secret[k] for k in ("secret", "key")
    ):
        raise ValueError("lessons.secret is { secret = <name>, key = <key> }")
    projects = raw.get("projects", {})
    if not isinstance(projects, dict) or not all(
        isinstance(p, str) and p for p in projects.values()
    ):
        raise ValueError("lessons.projects maps a lane to its project's slug")
    budgets = raw.get("budgets", {})
    if not isinstance(budgets, dict) or set(budgets) - set(_LESSON_MODES):
        raise ValueError(f"lessons.budgets names only {list(_LESSON_MODES)}")
    for mode, budget in budgets.items():
        if type(budget) is not int or budget <= 0:
            raise ValueError(f"lessons.budgets.{mode} is a positive whole number of characters")
    return Lessons(
        lookup=None,
        projects={str(lane): project for lane, project in projects.items()},
        budgets=dict(budgets),
        secret=(secret["secret"], secret["key"]),
        url=url,
        team=team,
    )


def with_lookup(config: WorkerConfig, env: Mapping[str, str]) -> WorkerConfig:
    """The worker configuration with its lessons read from Fidemra on the kernel's own token."""
    lessons = config.lessons
    if lessons is None:
        return config
    token = env.get(FIDEMRA_TOKEN, "").strip()
    if not token:
        raise SettingsError(f"missing required settings: {FIDEMRA_TOKEN} (worker [lessons] is set)")
    client = Fidemra(lessons.url, lambda: token)
    team = lessons.team

    def lookup(project: str) -> list[Any]:
        return list(client.list_approved(team, project))

    return dataclasses.replace(config, lessons=dataclasses.replace(lessons, lookup=lookup))


def with_agent_secrets(config: WorkerConfig, lanes: Mapping[str, Lane]) -> WorkerConfig:
    """`config` with the secret names the lanes give their agents (`WorkerConfig.agent_secrets`):
    what these read is given to no command under another name (sy-command-project-keys)."""
    given = {n for lane in lanes.values() for n in lane.secrets if n not in lane.command_secrets}
    return dataclasses.replace(config, agent_secrets=frozenset(given))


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
        if "doctrine" in raw:  # the runner doctrine's text, which every brief carries
            text = raw["doctrine"]
            if not isinstance(text, str) or len(json.dumps(text).encode()) > DOCTRINE_LIMIT:
                raise ValueError(
                    f"doctrine is text of at most {DOCTRINE_LIMIT} bytes as a brief holds it"
                )
            options["doctrine"] = raw["doctrine"]
        if "own-secrets" in raw:
            own = raw["own-secrets"]
            if not isinstance(own, list) or not all(isinstance(n, str) and n for n in own):
                raise ValueError("own-secrets is a list of Secret names")
            options["own_secrets"] = frozenset(own)
        if "lessons" in raw:
            options["lessons"] = lessons_config(raw["lessons"])
        providers = {n: Provider.parse(p) for n, p in dict(raw.get("providers", {})).items()}
        for name, template in providers.items():  # kinds the store knows, file kinds placed
            for kind in template.credentials:
                if kind not in KINDS:
                    raise ValueError(f"providers.{name}: unknown credential kind {kind!r}")
                (file,) = KINDS[kind]
                if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", file) and kind not in template.paths:
                    raise ValueError(
                        f"providers.{name}: credential kind {kind} is the file {file}: "
                        "credential-paths must say where it is mounted"
                    )
            # A template of a harness's name runs only on that harness's kinds (providers.KINDS).
            if wrong := harnesses.unsupported(name, template.credentials):
                raise ValueError(
                    f"providers.{name}: credential kind {wrong[0]} is not one the {name} harness "
                    f"runs on ({', '.join(harnesses.store_kinds(name))})"
                )
        return WorkerConfig(
            providers=providers,
            agents={mode: list(argv) for mode, argv in dict(raw.get("agents", {})).items()},
            secrets=secrets,
            services={name: str(url) for name, url in dict(raw.get("services", {})).items()},
            **options,
        )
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
    # The credential store the API writes (SORTYARD_CREDENTIAL_STORE): Jobs run on its
    # credentials only when it is the kubernetes store, whose Secrets a Job references.
    credential_store: str = "kubernetes"
    # Where each item's trace is sent (OTEL_EXPORTER_OTLP_*: sortyard.telemetry), and the headers
    # sent with it (which may hold a collector's key); no endpoint: tracing is off.
    otlp_endpoint: str | None = None
    otlp_headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    otlp_proxy: str | None = None
    # Where the kernel's metrics are sent (OTEL_EXPORTER_OTLP_METRICS_ENDPOINT, or the base
    # endpoint + /v1/metrics; SY-DEC-036 item 13); none: no metric is built.
    otlp_metrics_endpoint: str | None = None
    # The workspace the store's credentials belong to (SORTYARD_CREDENTIAL_WORKSPACE): Jobs
    # never run on a credential the registry holds as personal or as another workspace's.
    credential_workspace: str | None = None
    # The origin the console is opened at (SORTYARD_CONSOLE_URL), for the links Sortyard
    # publishes.
    console_url: str = CONSOLE_URL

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
        console_url = env.get("SORTYARD_CONSOLE_URL", "").strip().rstrip("/")
        if console_url and not re.fullmatch(r"https?://[A-Za-z0-9.:\[\]-]+", console_url):
            raise SettingsError("SORTYARD_CONSOLE_URL is an http(s) origin (no path, no user)")
        proxy = telemetry.proxy_of(env)
        try:  # each error names no URL's user information (telemetry._split)
            telemetry.proxy_host(proxy)
            otlp_endpoint = telemetry.endpoint_of(env)
            otlp_metrics_endpoint = telemetry.metrics_endpoint_of(env)
        except ValueError as error:
            raise SettingsError(str(error)) from None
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
            worker=with_lookup(worker_config(read("SORTYARD_WORKER_CONFIG").decode()), env),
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
            credential_store=env.get("SORTYARD_CREDENTIAL_STORE") or "kubernetes",
            otlp_endpoint=otlp_endpoint,
            otlp_headers=telemetry.headers_of(env),
            otlp_proxy=proxy,
            otlp_metrics_endpoint=otlp_metrics_endpoint,
            credential_workspace=env.get("SORTYARD_CREDENTIAL_WORKSPACE") or None,
            console_url=console_url or CONSOLE_URL,
        )

    def jobs(self, timeout: float = 15.0) -> Jobs:
        if self.kube_url is None:
            return KubeJobs.in_cluster(self.jobs_namespace, timeout=timeout)
        token_file = pathlib.Path(str(self.kube_token_file))
        context = (
            ssl.create_default_context(cafile=self.kube_ca_file) if self.kube_ca_file else None
        )
        return KubeJobs(
            self.kube_url,
            self.jobs_namespace,
            token=lambda: token_file.read_text().strip(),
            context=context,
            timeout=timeout,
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


def github_apps(settings: Settings) -> Apps[CheckOutput]:
    """The GitHub port: each repository's calls as the App that serves it, else the default."""

    def app(app_id: str, key: bytes) -> CheckOutput:
        connect = functools.partial(psycopg.connect, settings.conninfo)  # runs read once
        return CheckOutput(app_id, key, base_url=settings.github_api_url, connect=connect)

    try:
        default = app(settings.github_app_id, settings.github_app_key)
    except (ValueError, TypeError) as error:  # TypeError: a key that wants a password
        raise SettingsError(f"SORTYARD_GITHUB_APP_KEY_FILE: {error}") from None
    try:
        return Apps.build(default, settings.github_apps, app)
    except ValueError as error:
        raise SettingsError(str(error)) from None


_STORED = (
    "SELECT provider, model, effort FROM sortyard.provider_config"
    " WHERE (workspace_id, stage) = (%s, %s)"
)


def chosen(conninfo: str) -> Callable[[str, str], Sequence[Any]]:
    """The (provider, model, effort) a tenant's stage runs on: what the dashboard stored, else
    the stage's default."""

    def choose(tenant: str, mode: str) -> Sequence[Any]:
        with psycopg.connect(conninfo) as conn:
            return conn.execute(_STORED, [tenant, mode]).fetchone() or PROVIDER_DEFAULTS[mode]

    return choose


def credential_pool(settings: Settings, jobs: Jobs) -> StoreCredentialPool | None:
    """The stored credentials Jobs run on (SY-DEC-031): the kubernetes store's, in the worker
    namespace, read through the kernel's own client (metadata only). Where the credential
    Secrets are not there (workers in another cluster, which the chart makes none in) nothing is
    listed and Jobs keep their lane secrets. None with another store: its credentials are no
    Secrets a Job can reference."""
    if settings.credential_store != "kubernetes":
        return None
    if not isinstance(jobs, KubeJobs):
        return None
    connect = functools.partial(psycopg.connect, settings.conninfo)
    slots = Slots(KubernetesCredentialStore(jobs), connect)  # each slot by its pointer (R3)
    return StoreCredentialPool(slots, connect, workspace=settings.credential_workspace)


async def credential_upkeep(
    settings: Settings,
    jobs: KubeJobs,
    interval: float,
    sleep: Callable[[float], Awaitable[Any]],
) -> None:
    """Each pass: carry over each value the earlier release stored in its shared Secret of a
    kind (once, as a compare-and-set like any write: `revision.adopt`), then delete the value
    objects no slot has pointed at for a while (`revision.collect`)."""
    connect = functools.partial(psycopg.connect, settings.conninfo)
    store = KubernetesCredentialStore(jobs)

    def once() -> None:
        revision.adopt(
            connect,
            store,
            store.legacy,
            settings.credential_workspace,
            store.legacy_names,
            store.legacy_writers,
        )
        revision.collect(connect, store)

    while True:
        try:
            await asyncio.to_thread(once)
        except (CredentialStoreError, psycopg.Error) as error:
            log.warning("credential upkeep: %s", error)
        await sleep(interval)


_LAYER_PIN = (
    "SELECT definitions -> %s FROM sortyard.item_pin WHERE workspace_id = %s AND item_id = %s"
)


def pinned_layer_stack(
    connect: Callable[[], Any],
) -> Callable[[str, str], Mapping[str, Any] | None]:
    """The record of the layer stack an item is pinned to (tenant, item), exactly as adopted;
    None when it is pinned to the image's (scope default), has no pin, or its version cannot be
    read: the launcher composes the image's stack then (sy-project-agent-layer)."""

    def read(tenant: str, item: str) -> Mapping[str, Any] | None:
        with connect() as conn:
            if not pins_ready(conn):
                return None
            row = conn.execute(_LAYER_PIN, (definitions.LAYER_STACK, tenant, item)).fetchone()
            ref = row[0] if row is not None else None
            if not isinstance(ref, Mapping) or ref.get("scope") == "default":
                return None
            if not isinstance(ref.get("version"), int):
                return None
            found = definitions.version(
                conn, tenant, definitions.LAYER_STACK, ref["version"], ref.get("project_id")
            )
        return None if found is None else dict(found.record)

    return read


def compose_layers(record: Mapping[str, Any] | None, mode: str) -> tuple[layers.Layer, ...]:
    """The layers a Job of `mode` gets from a pinned stack's record (None: the image's)."""
    return layers.compose(layers.to_record(layers.shipped()) if record is None else record, mode)


def finding_filer(settings: Settings) -> FindingFiler:
    """Files the review findings an item merged with open in its project's backlog
    (sy-review-findings-filed), as references only: never a text the reviewer wrote."""
    connect = functools.partial(psycopg.connect, settings.conninfo)
    return FindingFiler(connect, web_of(settings.github_api_url))


def review_commenter(settings: Settings) -> ReviewCommenter:
    """Writes what an item's reviews found, in counts alone, on its pull request."""
    connect = functools.partial(psycopg.connect, settings.conninfo)
    return ReviewCommenter(github_apps(settings), connect, settings.lanes, settings.console_url)


def assemble(
    settings: Settings,
    tracer: telemetry.Tracer | None = None,
    meter: telemetry.Meter | None = None,
) -> Runtime:
    """Every owner of the shipped table on this deployment's database, GitHub Apps and
    cluster, each item's trace sent through `tracer` and its metric points through `meter`
    when given. Nothing is contacted here."""
    github = github_apps(settings)
    jobs = settings.jobs()
    pool = credential_pool(settings, jobs)
    connect = functools.partial(psycopg.connect, settings.conninfo)
    return build(
        credentials=pool,
        # Each Job's log is kept masked with the one redaction (I123), its pods read with a
        # request timeout of their own so a slow log never holds the collector's pass long.
        mask=redaction.masked,
        log_jobs=settings.jobs(timeout=LOG_TIMEOUT),
        # SY-DEC-028 (3): each model stage's run bound and resolved, against the store's values.
        # A provider configured with declared secrets and no stored kind runs on those alone,
        # and a pin resolves only to a credential of a kind its provider's template lists.
        stage_run=credential_precedence.stage_runs(
            connect,
            None if pool is None else pool.store,
            [name for name in settings.worker.providers if runs_on_declared(settings.worker, name)],
            {name: made.credentials for name, made in settings.worker.providers.items()},
        ),
        # ... and each worker Job runs on what its run resolved to, or is not made.
        resolved_run=credential_precedence.resolved_runs(connect),
        # SY-DEC-028 (4).1: each Job attempt's use of its stored credential, once its agent ran.
        credential_use=credential_precedence.credential_uses(connect),
        # And the push and report each ended Job's own result shows, on behalf of its run.
        worker_acts=credential_precedence.worker_acts(connect),
        connect=connect,
        lanes=settings.lanes,
        github=github,
        jobs=jobs,
        config=with_agent_secrets(settings.worker, settings.lanes),
        probes={RUNNER_POOL: runner_pool_probe(jobs)},
        choose=chosen(settings.conninfo),
        policy=settings.decisions,
        ci_outage=github_actions_outage,
        tracer=tracer,
        meter=meter,
        filed=source_finding(connect),
        # sy-project-agent-layer: each item's pinned layer stack, composed per Job mode.
        layer_stack=pinned_layer_stack(connect),
        compose=compose_layers,
        # sy-flake-two-strikes-v2: the flake registry on this deployment's database (its ticket
        # filing is the backlog's, which the kernel does not import).
        flakes=StoredFlakes(connect, settings.lanes),
    )


async def serve(
    settings: Settings,
    *,
    stop: asyncio.Event | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    collect_sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    upkeep_sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> int:
    """Run the worker, the observer loop, the log collector's loop (paced by
    `collect_sleep`) and the credential upkeep (paced by `upkeep_sleep`, never by the
    observer's `sleep`, so a pass of one is never taken for the other's) until `stop` is set
    (0) or one of them ends (1)."""
    tracer = (
        telemetry.Tracer(
            SERVICE,
            settings.otlp_endpoint,
            headers=settings.otlp_headers,
            proxy=settings.otlp_proxy,
        )
        if settings.otlp_endpoint
        else None
    )
    meter = (
        telemetry.Meter(
            SERVICE,
            settings.otlp_metrics_endpoint,
            headers=settings.otlp_headers,
            proxy=settings.otlp_proxy,
        )
        if settings.otlp_metrics_endpoint
        else None
    )
    runtime = assemble(settings, tracer, meter)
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
    if runtime.exporter is not None:  # each item's trace and metrics (I123; SY-DEC-036 13)
        tasks.append(asyncio.create_task(runtime.exporter.run(settings.interval), name="traces"))
    if runtime.closer is not None:  # a withdrawn item's open pull request, closed with why
        tasks.append(asyncio.create_task(runtime.closer.run(settings.interval), name="withdrawn"))
    filer = finding_filer(settings)  # the findings a merged item left open, in its backlog
    tasks.append(asyncio.create_task(filer.run(settings.interval), name="findings-filed"))
    commenter = review_commenter(settings)  # each item's reviews, in counts, on its pull request
    tasks.append(asyncio.create_task(commenter.run(settings.interval), name="review-comment"))
    if runtime.collector is not None:
        tasks.append(
            asyncio.create_task(
                runtime.collector.run(settings.interval, collect_sleep), name="job-logs"
            )
        )
    jobs = settings.jobs()
    launcher = (
        sign_in_launcher.from_env(jobs, functools.partial(psycopg.connect, settings.conninfo))
        if isinstance(jobs, KubeJobs)
        else None
    )
    if launcher is not None:
        tasks.append(asyncio.create_task(launcher.run(settings.interval, sleep), name="sign-in"))
    if isinstance(jobs, KubeJobs) and settings.credential_store == "kubernetes":
        tasks.append(
            asyncio.create_task(
                credential_upkeep(settings, jobs, settings.interval, upkeep_sleep),
                name="credentials",
            )
        )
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
        if runtime.exporter is not None:  # sent before it stops
            await asyncio.to_thread(runtime.exporter.run_pass)
            for sender in (tracer, meter):
                if sender is not None:
                    await asyncio.to_thread(sender.close)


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
