# Infrastructure integrations: Kubernetes, tracing, logging

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [4. Synthetics](../components/04-synthetics.md) (part: traces and kept logs), [1. Job runner](../components/01-job-runner.md) (the Kubernetes side), the Helm chart [`charts/sortyard`](../../../charts/sortyard).
**State:** partial. Kubernetes Jobs, RBAC and the chart are built; per-item OTLP traces and masked kept logs are built; metrics and API tracing are not (SORTYARD-330, Backlog).

This subsystem is the layer between Sortyard and the platform it runs on. It has three parts.
**Kubernetes:** the chart that installs every service, and the jobs port that creates one
worker Job per dispatch with exactly the RBAC it needs. **Tracing:** one OTLP trace per item,
sent by the kernel to an OTLP/HTTP collector (SigNoz on the estate). **Logging:** each worker
Job's container logs, masked once and kept in Postgres, so they outlive the pod. All three use
the standard library only, with no Kubernetes or OpenTelemetry SDK.

## Boundary

Inside:

- The Helm chart: templates [`charts/sortyard/templates/`](../../../charts/sortyard/templates), [`values.yaml`](../../../charts/sortyard/values.yaml), the migration Job.
- The jobs port and its Kubernetes client ([`lane/jobs.py`](../../../src/sortyard/lane/jobs.py)) and the Job manifest ([`manifest`](../../../src/sortyard/lane/worker.py#L1095)).
- The trace exporter ([`telemetry.py`](../../../src/sortyard/telemetry.py)), trace recording ([`lane/traces.py`](../../../src/sortyard/lane/traces.py)), derived ids ([`kernel/trace_ids.py`](../../../src/sortyard/kernel/trace_ids.py)).
- The log collector ([`lane/joblog.py`](../../../src/sortyard/lane/joblog.py)) and its reads ([`getItemLog`](../../../spec/openapi.json#L18276), `sortyard logs`).

Outside:

- What a Job does inside its containers (clone, agent, push, witness): [harness runner](03-harness-runner.md).
- When a Job is launched, failed over or released: [job orchestrator](04-job-orchestrator.md) and the [harness runner](03-harness-runner.md)'s launcher.
- Which credential a Job gets: [credential manager](02-credential-manager.md); the chart only grants the Secret rights.
- The redaction rules themselves: [evidence and doctrine](10-evidence-and-doctrine.md) ([`redaction.py`](../../../src/sortyard/redaction.py#L79)).
- Environments per job class and layered workspaces (designed): [environment and workspace](13-environment-and-workspace.md).

## Abstractions it provides

| Contract | What it promises | Code and API |
|---|---|---|
| **Jobs port** | Launch a Job with its brief (ConfigMap) and per-job Secret, both owned by the Job; read status from the result container's termination message; read container logs from a time, up to a size; delete only collected pods; list earlier dispatches; refresh a per-job token. Stateless: every answer is read from the cluster. Errors name the request and status, never a body. | [`Jobs`](../../../src/sortyard/lane/jobs.py#L150), [`KubeJobs`](../../../src/sortyard/lane/jobs.py#L309), [`launch`](../../../src/sortyard/lane/jobs.py#L417), [`delete_collected`](../../../src/sortyard/lane/jobs.py#L613), [`logs`](../../../src/sortyard/lane/jobs.py#L790) |
| **Worker Job shape** | `backoffLimit: 0`, `activeDeadlineSeconds` from the stay, `restartPolicy: Never`, no service-account token, one init container (`clone`) and containers `agent`, `push` and (with a start key) `witness`; the pod carries finalizer `sortyard.dev/collect` until its results are collected. The agent runs non-root on a read-only root filesystem. | [`manifest`](../../../src/sortyard/lane/worker.py#L1095), [pod](../../../src/sortyard/lane/worker.py#L1222), [`AGENT_SECURITY`](../../../src/sortyard/lane/worker.py#L177), [`COLLECT_FINALIZER`](../../../src/sortyard/lane/jobs.py#L77) |
| **Least-privilege RBAC** | The kernel's Role in the worker namespace grants only what the port calls: Jobs (create, get, list, patch, delete), pods (list, patch), pods/log (get), ConfigMaps (create, delete), Secrets (create, get, patch, delete). No exec, no cluster scope. A test holds the list to the port's real requests. | [`kernel.yaml`](../../../charts/sortyard/templates/kernel.yaml#L79) |
| **Credential namespace** | Each credential value is a Secret of its own in `sortyard-credentials`; API and kernel get create, get, delete there and nothing else. | [`credentials.yaml`](../../../charts/sortyard/templates/credentials.yaml#L31) |
| **One trace per item** | Trace id = first 16 bytes of SHA-256 over workspace and item; span ids likewise from a stay's sequence or a Job's dispatch and attempt. Any process computes them; nothing is stored to find a trace. | [`trace_id`](../../../src/sortyard/kernel/trace_ids.py#L59), [`span_id`](../../../src/sortyard/kernel/trace_ids.py#L65) |
| **Trace id on reads** | `getItem` and `getItemLog` return `trace_id`; the worker prints `trace_id=… span_id=…` in its log. | [`getItem`](../../../spec/openapi.json#L16956) ([handler](../../../src/sortyard/api/handlers.py#L2716)), [`getItemLog`](../../../src/sortyard/api/handlers.py#L1809), [`worker.py`](../../../src/sortyard/services/worker.py#L2063) |
| **Safe span attributes** | An attribute is a name, a number or a flag. A string that is not a short name, or that the redaction would change, is left out. Prompts, findings, log text and tokens cannot reach the collector. | [`attribute`](../../../src/sortyard/telemetry.py#L74) |
| **Non-blocking export** | A bounded outbox (4096 spans) flushed every 5 s in batches of 256; a failed batch is requeued; only a full outbox drops (oldest first, counted). No redirect followed. | [`Tracer`](../../../src/sortyard/telemetry.py#L153), [`flush`](../../../src/sortyard/telemetry.py#L229), [`_export`](../../../src/sortyard/telemetry.py#L281) |
| **Kept, masked Job log** | Each dispatch's container lines, masked once as a block, kept in order with container and print time, capped at 2 MiB with a marker line; ends `complete` or `incomplete`. What a reviewer wrote stays stored and is withheld from the read. | [`LogCollector`](../../../src/sortyard/lane/joblog.py#L165), [`LOG_CAP`](../../../src/sortyard/kernel/store.py#L545); [`getItemLog`](../../../spec/openapi.json#L18276) ([handler](../../../src/sortyard/api/handlers.py#L1780)); CLI [`sortyard logs`](../../../src/sortyard/services/cli.py) |

## Abstractions it depends on

| Contract | Provider today |
|---|---|
| A Kubernetes API reachable in-cluster (service-account token) or remote (server, token, CA) | the cluster; [`KubeJobs.in_cluster`](../../../src/sortyard/lane/jobs.py#L337); chart `kernel.workers.sameCluster` / `clusterSecret` ([`values.yaml`](../../../charts/sortyard/values.yaml#L318)) |
| Postgres for log lines, trace rows and the item projection | chart StatefulSet ([`postgres.yaml`](../../../charts/sortyard/templates/postgres.yaml#L21)) or external; schema from the migration Job ([`migrations.yaml`](../../../charts/sortyard/templates/migrations.yaml#L33), a post-install and pre-upgrade hook, so an upgrade's schema lands before its new pods) |
| A durable workflow engine | [job orchestrator](04-job-orchestrator.md): Temporal `temporalio/server:1.32.2` pinned by digest ([`values.yaml`](../../../charts/sortyard/values.yaml#L108)), Deployment and schema Job in [`engine.yaml`](../../../charts/sortyard/templates/engine.yaml#L193) |
| An OTLP/HTTP collector that accepts JSON | SigNoz on the estate, through a tailnet proxy (`observability.otlpProxy`). **Not verified** that it receives spans today. |
| One redaction function | [evidence and doctrine](10-evidence-and-doctrine.md): [`masked`](../../../src/sortyard/redaction.py#L79) |
| The item's stays and Job ends, as recorded | [job orchestrator](04-job-orchestrator.md) and [harness runner](03-harness-runner.md): `item_run`, `trace_job` writes from the launcher and observer |

## Mechanics

### What the chart installs

| Workload | Template | Notes |
|---|---|---|
| `sortyard-api` Deployment + Service | [`api.yaml`](../../../charts/sortyard/templates/api.yaml) | own ServiceAccount when the kubernetes credential store is used ([L238](../../../charts/sortyard/templates/api.yaml#L238)); Role: `get` on the four `sortyard-credential-<kind>` Secrets ([L269](../../../charts/sortyard/templates/api.yaml#L269)); with sign-in enabled (`kernel.signIn.image` set), also `get` and `patch` on the channel Secret `sortyard-sign-in-claude` ([L284](../../../charts/sortyard/templates/api.yaml#L284)) |
| `sortyard-kernel` Deployment | [`kernel.yaml`](../../../charts/sortyard/templates/kernel.yaml#L122) | 1 replica, `Recreate`; init container `wait-engine`; token mounted only when Jobs run in this cluster ([L155](../../../charts/sortyard/templates/kernel.yaml#L155)) |
| `sortyard-engine` Deployment + schema Job | [`engine.yaml`](../../../charts/sortyard/templates/engine.yaml#L327) | `engine.enabled`; history kept `7d` |
| `sortyard-red-main` Deployment | [`red-main.yaml`](../../../charts/sortyard/templates/red-main.yaml#L43) | 1 replica; no service-account token |
| `sortyard-postgres` StatefulSet | [`postgres.yaml`](../../../charts/sortyard/templates/postgres.yaml#L21) | `postgres.enabled` |
| migration Job | [`migrations.yaml`](../../../charts/sortyard/templates/migrations.yaml#L33) | applies `charts/sortyard/migrations/*.sql`, every pending file in one transaction ([`migrate.sh`](../../../charts/sortyard/migrations/migrate.sh#L86)) |
| sign-in channel and staging Secrets, sign-in ServiceAccount and Role | [`api.yaml`](../../../charts/sortyard/templates/api.yaml#L348) | `kernel.signIn.image` set; get/patch on the channel, patch on staging |
| worker Jobs `sy-<item>-<n>` | created at run time by the kernel | not in the chart |

The chart refuses bad combinations at render time: kernel without engine, red-main without
kernel, a missing App key Secret, `clusterSecret` with `sameCluster=true` ([`kernel.yaml`](../../../charts/sortyard/templates/kernel.yaml#L17)).

### RBAC map

```mermaid
flowchart LR
    KSA["kernel ServiceAccount"] -->|"jobs, pods, pods/log, configmaps, secrets"| WNS["worker namespace"]
    KSA -->|"secrets create get delete"| CNS["sortyard-credentials namespace"]
    ASA["api ServiceAccount"] -->|"get four credential Secrets by name"| WNS
    ASA -->|"with sign-in: get patch channel Secret"| WNS
    ASA -->|"secrets create get delete"| CNS
    SSA["sign-in ServiceAccount"] -->|"get patch channel, patch staging"| WNS
    JOB["worker Job pod"] -.->|"no token mounted"| NONE["no API access"]
    RM["red-main pod"] -.->|"no token mounted"| NONE
```

### Data model

| Table | Migration | Holds |
|---|---|---|
| `job_log` | [`0026_job_log.sql`](../../../charts/sortyard/migrations/0026_job_log.sql#L24) | one row per dispatch: lines, bytes, `truncated`, `drained` Jobs, `complete_at`, `incomplete`; `trace_id` added by 0027 |
| `job_log_line` | [0026 L39](../../../charts/sortyard/migrations/0026_job_log.sql#L39) | numbered lines with container and print time, masked |
| `job_log_cursor` | [0026 L52](../../../charts/sortyard/migrations/0026_job_log.sql#L52) | per Job and container: last kept print time and count, written with the lines |
| `trace_job` | [`0027_traces.sql`](../../../charts/sortyard/migrations/0027_traces.sql#L19) | one row per Job attempt: facts (mode, provider, model, effort, limits), end outcome, counts and stats; names and numbers only |
| `trace_sent` | [0027 L34](../../../charts/sortyard/migrations/0027_traces.sql#L34) | items whose root span was sent |
| `trace_part_sent` | [`0031_trace_parts.sql`](../../../charts/sortyard/migrations/0031_trace_parts.sql#L8) | each `stay:<seq>` or `job:<dispatch>:<attempt>` span sent while the item ran |
| `metric_part_counted` | [`0044_metric_parts.sql`](../../../charts/sortyard/migrations/0044_metric_parts.sql#L9) | each `stay:<seq>`, `job:<dispatch>:<attempt>` or `item` the kernel's meter counted (apart from the spans sent) |

### Main path: one dispatch, from Job to trace and log

```mermaid
sequenceDiagram
    participant L as launcher in kernel
    participant K8 as Kubernetes API
    participant DB as Postgres
    participant OB as observer
    participant LC as log collector
    participant TE as trace exporter
    participant OT as OTLP collector
    L->>DB: trace_job started, facts
    L->>K8: create Job, brief ConfigMap, per-job Secret
    loop each pass
        LC->>K8: pods/log per container since cursor
        LC->>DB: masked lines and cursor in one transaction
        OB->>K8: Job status and termination message of push
    end
    OB->>DB: trace_job ended, outcome and stats
    TE->>DB: finished stays and Jobs not yet sent
    TE->>DB: trace_part_sent row first
    TE->>OT: POST v1/traces, OTLP JSON, batched
    L->>K8: release, only after results and logs are collected
    LC->>DB: job_log complete, or incomplete if the pod was gone
```

### Spans

Resource `service.name=sortyard-kernel` ([`SERVICE`](../../../src/sortyard/services/kernel.py#L120)).
Root `sortyard.item` (sent once, when the item ends), `stay <state>` per stay, `job <mode>` per
Job attempt, with `sortyard.item.*`, `sortyard.stay.*`, `sortyard.job.*`, `sortyard.harness.*`
and `sortyard.agent.*` attributes. Agent stats are the fixed `STATS` list: turns, tool calls,
token counts, and per command class (`pytest_all`, `pytest_files`, `git`, `build`, `lint`,
`other`) calls, seconds and failures ([`STATS`](../../../src/sortyard/kernel/trace_ids.py#L23)).
A Job that Kubernetes stopped at its deadline (`DeadlineExceeded`) is `timed-out`
([`DEADLINE_REASON`](../../../src/sortyard/lane/traces.py#L55)). Items that ended more than a day
ago are not sent ([`RECENT`](../../../src/sortyard/lane/traces.py#L56)).

### Configuration

| Setting | Chart value | Effect |
|---|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `observability.otlpEndpoint` ([L33](../../../charts/sortyard/values.yaml#L33)) | `<it>/v1/traces`; empty: no span is built |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | none | full URL instead |
| `OTEL_EXPORTER_OTLP_HEADERS` | none (the kernel template does not render it) | `k=v,k=v` |
| `SORTYARD_OTLP_PROXY` | `observability.otlpProxy` ([L38](../../../charts/sortyard/values.yaml#L38)) | `http://host:port` only, no credential; else the kernel exits 2 ([`kernel.py`](../../../src/sortyard/services/kernel.py#L266)) |
| `SORTYARD_JOBS_NAMESPACE`, `SORTYARD_KUBE_*` | `kernel.workers.*` | where Jobs run and how the kernel reaches that cluster |

Only the kernel exports traces. The API, red-main and engine export none.

## Intended use

- **Operators:** install and upgrade with Helm ([`docs/install.md`](../../install.md); the estate follower on Pegasus, [operations](../operations.md#the-follower-and-pins)); read an item's log with `sortyard logs ITEM --follow`; open the item's trace in SigNoz by `trace_id`.
- **Lead and owner:** per-stay and per-Job timing and agent stats in SigNoz, to see where time goes.
- **Other subsystems:** the orchestrator launches through the jobs port; the harness runner's results come back through the termination message; evidence relies on logs being drained before delete (R4).

## Doctrine it carries

- [R4](../doctrine.md#r4-collect-before-delete): a Job's pod is held by `sortyard.dev/collect` until its results and logs are read; `trace_job` is ended before a failover or cleanup can delete the Job; a log whose pod vanished is marked `incomplete`, never silently short.
- [R3](../doctrine.md#r3-fenced-writes): credential values live as never-modified Secrets in their own namespace, with rights confined there ([`credentials.yaml`](../../../charts/sortyard/templates/credentials.yaml#L1)).
- [R1](../doctrine.md#r1-one-credential-one-place): the Job manifest is the one place an agent's environment is assembled, and drops every other model credential when one is chosen ([`manifest`](../../../src/sortyard/lane/worker.py#L1161)).
- [R2](../doctrine.md#r2-use-is-evidence-not-inference): the `witness` container is a separate container whose termination message the agent's user cannot write.
- [R9](../doctrine.md#r9-no-finding-is-dropped): a review's full result is read from the kept log (`FULL_MARKER`), not the 4096-byte termination message ([`worker.py`](../../../src/sortyard/lane/worker.py#L204)).

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| Collector unreachable or refusing | none; kernel log `trace export to <host> failed`, batch kept | no | no |
| Outbox full (long outage) | none; oldest spans dropped and counted in `Tracer.dropped` (not exported anywhere) | no | no |
| No OTLP endpoint | none; no span is built | no | no |
| Bad `SORTYARD_OTLP_PROXY` | kernel exits 2 at start | API still serves | no |
| Pod gone before its log was read | `getItemLog` `incomplete: true`; `sortyard logs --follow` exits 3 | **Not verified** | no |
| Log over 2 MiB per dispatch | `truncated`, one marker line last | as API | no |
| Kubernetes API error | none; `JobsError` names request and status in the kernel log; the Job is kept for the next look | item stays in state | no |
| Job hits `activeDeadlineSeconds` | the Job fails; the observer ends the stay at once through `@ended` on the table's failure route ([`_observe`](../../../src/sortyard/lane/worker.py#L2162)), not at the stay's limit. `timed-out` is only the trace's classification ([`DEADLINE_REASON`](../../../src/sortyard/lane/traces.py#L55)) | item moves on | no |
| Engine not answering at kernel start | `wait-engine` init container fails; pod restarts | API answers 503 `engine` on admission | no |
| Chart misconfiguration | `helm` render fails with the named value | n/a | no |

## Built vs designed

Built: the chart with API, kernel, engine, red-main, Postgres and migrations; least-privilege
Roles; the jobs port over the Kubernetes HTTP API with contract fixtures
([`tests/contracts/kubernetes`](../../../tests/contracts/kubernetes)); per-item traces with
spans sent while the item runs (0031); kept masked logs (0026) with `getItemLog` and
`sortyard logs`; OTLP contract fixtures ([`tests/contracts/otlp`](../../../tests/contracts/otlp)).

Not built:

- **SORTYARD-330** `sy-observability-export` (Backlog): metrics (no Prometheus or OTLP metrics) and tracing from the API.
- Exception reports from products (SY-DEC-032's error-source port): design.
- Event read API (`listEvents`, `streamEvents`): design, not served.
- **SORTYARD-300** `sy-hand-actions-metric` and **SORTYARD-314** `sy-lane-hour-rate` (Backlog): measures that would come from these traces and the ledger.
- **SORTYARD-293** `sy-install-as-merge` and **SORTYARD-291** `sy-worker-from-kernel-release` (Backlog): a chart or worker change still installs through the estate follower, not as a merge.
- **SORTYARD-294** `sy-environments-per-job-class` (Backlog): one worker image per lane today.
- Cluster-level logs of the API, kernel and red-main go to stdout only; nothing collects them in the chart.

## Standing alone

The jobs port is a self-contained Kubernetes client: given a namespace, a Role like the one
above and a manifest builder, it offers launch, status, logs and collect-before-delete to any
caller. The tracing side needs only the derived-id function, a table of what has ended, and an
OTLP endpoint; it could expose "trace of any entity with a stable id" to other services. The
log collector needs the jobs port, a redaction function and Postgres; it could expose kept,
masked, resumable logs for any Job. What none of them provide alone: metrics, alerting, or a
place for the services' own process logs.
