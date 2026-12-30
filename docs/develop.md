# Developing Sortyard

## Quickstart by hand: a running, empty Sortyard on a local cluster

`./replica/replica.sh up` does all of this, and more, in one command
([the local replica](../AGENTS.md#local-replica)). These are the steps by hand, for the API and
its Postgres alone.

You need [Docker](https://docs.docker.com/get-docker/),
[kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation),
[kubectl](https://kubernetes.io/docs/tasks/tools/) and
[Helm 3](https://helm.sh/docs/intro/install/) (tested with kind v0.25.0, kubectl v1.31.4 and
Helm v3.16.3). Run every command from the repository root.

```sh
# 1. A throwaway Kubernetes cluster.
kind create cluster --name sortyard

# 2. Build the image and hand it to the cluster (no registry needed). The tag must match
#    appVersion in charts/sortyard/Chart.yaml, which is what the chart deploys by default.
docker build -t ghcr.io/sortyard/sortyard:0.1.0 .
kind load docker-image ghcr.io/sortyard/sortyard:0.1.0 --name sortyard

# 3. Install: the API service + Postgres, configured by charts/sortyard/values.yaml. Helm
#    returns once the migration Job has created the schema in the empty database
#    (its log: kubectl logs job/sortyard-migrate).
helm install sortyard charts/sortyard
kubectl rollout status statefulset/sortyard-postgres --timeout=180s
kubectl rollout status deployment/sortyard-api --timeout=180s

# 4. Talk to it.
kubectl port-forward svc/sortyard-api 8080:8080 &
curl http://localhost:8080/readyz    # {"status": "ready", "database": "ok"}
curl http://localhost:8080/v1/info   # {"name": "sortyard", "version": "0.1.0", "services": [...]}
```

`/readyz` is ready only once the API reaches Postgres; `/healthz` is liveness. To remove
everything: `kind delete cluster --name sortyard`.

Every setting lives in the one values file, `charts/sortyard/values.yaml`. To use an existing
Postgres instead of the bundled one:
`helm install sortyard charts/sortyard --set postgres.enabled=false --set postgres.external.host=<host> --set postgres.auth.existingSecret=<secret with key "password">`.

## Develop locally (Python 3.11+)

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
ruff check . && ruff format --check .   # lint
mypy                                     # strict typecheck
pytest                                   # tests/ (chart tests need helm on PATH)
pytest spec                              # the schema + OpenAPI tests
python -m sortyard.models.codegen --check   # generated models match spec/ (CI fails on drift)
sortyard-api                             # serves on :8080; SORTYARD_DATABASE_HOST/PORT locate Postgres
```

The migration, ledger and API tests (`tests/test_migrations.py`, `tests/test_api_*.py`) run
against a real Postgres and are skipped without one. Point them at any server you may create
databases on, using the standard libpq variables (each run creates and drops its own database):

```sh
docker run -d --name sortyard-pg -e POSTGRES_PASSWORD=pw -p 5432:5432 postgres:16-alpine
PGHOST=localhost PGUSER=postgres PGPASSWORD=pw pytest tests/test_migrations.py   # needs psql
```

The console (`/console/`) is a build output, not in git (SY-DEC-030). Build it from `console/`
(Node 24, the version the image uses) before serving or testing it:

```sh
cd console && npm ci && npm run typecheck && npx vitest run && npm run build   # writes src/sortyard/console/static
```

Without the build, `sortyard-api` serves everything else and answers `/console/` with 503
`console_not_built`, and the bundle checks (`tests/test_console_bundle.py`) skip, naming the
build; CI sets `SORTYARD_REQUIRE_CONSOLE=1`, so there they fail instead. The image builds the
bundle itself (the Dockerfile's `console` stage), so an installed image always has it.

## CI

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs these checks on every pull request
to `main` and every push to `main`, plus `helm lint`, `helm template` and a container build. Its
job `test` gathers the results and is the one required status check on `main` (strict, up to date
with `main`). The replica boot runs nightly and on demand in
[`.github/workflows/slow.yml`](../.github/workflows/slow.yml).

## Layout

| Path | What |
|---|---|
| `src/sortyard/services/` | The §4 services, one console script each: `sortyard-api`, `sortyard-context-assembler`, `sortyard-eval-runner`, `sortyard-sensor-runner`, `sortyard-integrator` (the conductor's was removed with the shadow conductor, SY-DEC-027), and the kernel, worker, red-main and backlog entry points. The Eval Runner takes the eval runs requested through the API, runs the deterministic ones' checks, and records each verdict with a ledger event. The Context Assembler, Sensor Runner and Integrator are stubs that start, log and idle. |
| `src/sortyard/api/` | The API's REST surface: the §7 permission matrix (`permissions.py`), tokens (`auth.py`), routing, handlers and the Postgres store with its audit/ledger writes. |
| `src/sortyard/models/` | The §3 data models, generated from `spec/` (`codegen.py` is the generator). |
| `charts/sortyard/` | The Helm chart: API Deployment + Service, Postgres StatefulSet + Service + Secret, the migration Job, and (opt-in) the workflow engine server on Postgres and the kernel service with its worker Role. |
| `charts/sortyard/migrations/` | The SQL migrations (§3 tables + event ledger; 0002: the API token store) and `migrate.sh`, the Job's runner. |
| `Dockerfile` | One image for every service; the Deployment's `command` picks the entry point. It is also the base of a lane's worker image (it has `sortyard-worker` and `git`, and no agent). Its first stage builds the console bundle from `console/`. |
| `console/` | The console source (React, TypeScript, Tailwind; Vitest). `npm run build` writes the bundle to `src/sortyard/console/static/`, which git ignores. |
| `spec/` | The §3 JSON Schemas and the OpenAPI spec, with their tests. |
| `worker/` | The agent worker image: the agent command (Claude Code, Codex), its sandbox and the CI services helper, with their tests ([`worker/README.md`](../worker/README.md)). |
| `replica/` | The one-command local replica: `replica.sh` (kind + this chart + fake outside providers), its kind config, values overrides, fakes, its lane file, its bootstrap declaration (`bootstrap.toml`) and its worker image (`replica/worker/`). |
| `tests/` | Tests for the package, chart, CI, replica, the docs and `AGENTS.md`. |
| `docs/findings/` | Friction found while building the repo's own foundations, filed as findings ([`contributor-foundation.md`](findings/contributor-foundation.md)). |
| `docs/goldfish/` | Goldfish reports: a zero-context agent runs the documented install and files every point of friction ([`phase-1-install-smoke.md`](goldfish/phase-1-install-smoke.md)). |
