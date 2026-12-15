# Components

The platform is eighteen components, each owning a stable surface (an API, versioned
definitions, events) and nothing more. The list is the platform vision's (meta-harness
`PLATFORM-VISION.md`, owner intent I124, 2026-12-09): the owner named the first eleven, and the
analysis of 2026-12-09 added the last seven.

Each page gives what the component owns, its surface, how it works today with links to the
code, built versus vision, the doctrine rules it holds, and its decisions and board entries.
Each names the commit it was checked against. Words are as in [Concepts](../concepts.md).

| # | Component | Owns | State at `c8cd61d4` |
|---|---|---|---|
| 1 | [Job runner](01-job-runner.md) | One job to completion in isolation: start, stop, collect, delete | **Built** |
| 2 | [Orchestration](02-orchestration.md) | Scheduling across items and lanes, dependencies, slots, retries, limits | **Partial**: no drain, no budget gate; installs outside |
| 3 | [Runtime harness](03-runtime-harness.md) | The agent in the job: brief, command, deadline, attested answer | **Partial**: one image, briefs in kernel code, no adapter contract |
| 4 | [Synthetics](04-synthetics.md) | Traces, logs, stats, red-main, canaries, reports | **Partial**: traces, logs and first metrics; report not running |
| 5 | [Workflow system](05-workflow-system.md) | Declarative state tables and decision policies, pinned per item | **Partial**: one workflow ("change") |
| 6 | [Layered persistence](06-layered-persistence.md) | Each job's file view from ordered layers | **Not built**: checkout plus brief |
| 7 | [Memory systems](07-memory-systems.md) | Lessons across jobs, promoted by review | **Not built** |
| 8 | [RPC](08-rpc.md) | Control and steering of work in flight | **Partial**: answers at stops; no steering in flight |
| 9 | [API control plane](09-api-control-plane.md) | The one front door, with audit | **Built**: 94 of 245 specified operations served; audit not readable by API |
| 10 | [Harness provider interface](10-harness-provider-interface.md) | Credentials, sign-in, resolution, use evidence | **Partial**: no budgets, two vendors, no gateways |
| 11 | [User interface](11-user-interface.md) | Console and concierge, only through the API | **Partial**: console built; concierge and user views not |
| 12 | [Planner](12-planner.md) | Ask → spec of record and job graph | **Not built**: admission gate and backlog only |
| 13 | [Policy and identity](13-policy-and-identity.md) | Principals, roles, two-party audit, decision policy | **Partial**: no machine principal; standing start not merged |
| 14 | [Environment provisioning](14-environment-provisioning.md) | Toolchain, services, network, sandbox per job class | **Not separate**: one image per lane |
| 15 | [Budget and capacity](15-budget-and-capacity.md) | Usage, spend, quotas, back-pressure | **Capacity only**: failover and wait on quota reset |
| 16 | [Evals and tuning](16-evals-and-tuning.md) | Compare parameter versions on outcomes, promote | **Data only** |
| 17 | [Connectors and events](17-connectors-and-events.md) | GitHub, CI, events, notifications, tools | **Partial**: GitHub and CI by polling; no event bus |
| 18 | [Definitions registry](18-definitions-registry.md) | Versioned, pinned definitions with history | **Partial**: workflow kinds only |

## Where each lives in the code

| Area | Code | Components |
|---|---|---|
| API service | `src/sortyard/services/api.py`, `src/sortyard/api/` | 9, 10, 13, 18 |
| Kernel service | `src/sortyard/services/kernel.py`, `src/sortyard/kernel/`, `src/sortyard/lane/` | 1, 2, 3, 5, 12, 17 |
| Worker containers | `src/sortyard/services/worker.py` | 1, 3, 10 |
| Engine boundary | `src/sortyard/engine/` | 2 |
| Credentials | `src/sortyard/secrets/`, `src/sortyard/credential_precedence.py` | 10, 15 |
| Identity | `src/sortyard/principals.py`, `src/sortyard/auth/` | 13 |
| Definitions | `src/sortyard/definitions.py` | 18 |
| Telemetry | `src/sortyard/telemetry.py`, `src/sortyard/lane/traces.py` | 4 |
| Outside the kernel | `src/sortyard/services/red_main.py`, `findings_filed.py`, `report/` | 4, 17 |
| Console | `console/`, `src/sortyard/console/` | 11 |
| Chart and schema | `charts/sortyard/` (templates, migrations) | all |
| Contract | `spec/openapi.json`, `spec/*.schema.json` | 9 |
| Estate (not this repo) | `noncelogic/estate-gitops`: `sortyard-onprem/`, `sortyard-worker/`, `sortyard-kernel/` | ops, 3, 14 |

The services in one image: `sortyard-api`, `sortyard-kernel`, `sortyard-red-main`, and the
worker entry point `sortyard-worker`. `sortyard-context-assembler`, `sortyard-eval-runner`,
`sortyard-sensor-runner` and `sortyard-integrator` are stubs that idle and are not deployed.
