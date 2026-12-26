# Harness runner

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [1. Job runner](../components/01-job-runner.md), [3. Runtime harness](../components/03-runtime-harness.md)
**State:** built for one harness shape (an argv on standard input, run in four containers of one Kubernetes Job); the adapter contract for other harnesses is designed only (SORTYARD-336).

The harness runner turns one dispatch of a build, fix or review into one Kubernetes Job, runs
the configured agent command in it under a hard time limit, and turns what the Job leaves
behind into one outcome for the item's workflow. It never talks to a model. It builds the
brief, chooses the command and the credential, seals what the agent says, pushes what the
agent committed, records the evidence, keeps the log, and deletes the Job only after all of
that is read ([R4](../doctrine.md#r4-collect-before-delete)). Terms: [Job, brief, dispatch,
use evidence, kept log](../concepts.md#running-and-evidence).

## Boundary

Inside:

- the two owners `executor` (building, fixing, fixing-checks) and `reviewer` (reviewing), both
  [`Launcher`](../../../src/sortyard/lane/worker.py#L1650);
- the brief ([`brief`](../../../src/sortyard/lane/worker.py#L864)) and the Job manifest
  ([`manifest`](../../../src/sortyard/lane/worker.py#L1095));
- the jobs port over the Kubernetes API ([`lane/jobs.py`](../../../src/sortyard/lane/jobs.py));
- the in-pod entry point `sortyard-worker clone|agent|push|witness|probe`
  ([`services/worker.py`](../../../src/sortyard/services/worker.py#L2037));
- per-Job GitHub tokens: mint, refresh, revoke ([`_refresh`](../../../src/sortyard/lane/worker.py#L2402),
  [`sweep`](../../../src/sortyard/lane/worker.py#L2294));
- capacity failover within one dispatch ([`_failover`](../../../src/sortyard/lane/worker.py#L2473));
- collect-before-delete ([`release`](../../../src/sortyard/lane/worker.py#L2314)) and the kept log
  ([`LogCollector`](../../../src/sortyard/lane/joblog.py#L165)).

Outside:

- when a stay starts, its limit, and what an outcome leads to: the
  [job orchestrator](04-job-orchestrator.md) and the state table ([workflow management](05-workflow-management.md));
- which stored credential a stage run resolves to, and the credential store:
  [credential manager](02-credential-manager.md);
- the worker image, the needs a lane declares, the sandbox shape as a definition, and the
  workspace as layers: [environment and workspace](13-environment-and-workspace.md);
- GitHub pull requests, CI and merge (the lane adapters in
  [`lane/github.py`](../../../src/sortyard/lane/github.py)): [notifications and connectors](07-notifications-and-connectors.md);
- the cluster, tracing export and log storage plumbing: [infrastructure integrations](14-infrastructure-integrations.md);
- the doctrine text and its sealing rules as a whole: [evidence and doctrine](10-evidence-and-doctrine.md).

## Abstractions it provides

| Contract | What it promises | Where |
|---|---|---|
| **Owner call** `launch(call)` | Makes the dispatch's Job, or answers at once (`unrunnable`, `capacity`). Safe to call again: the Job name is derived from tenant, item and dispatch, so a repeat finds the Job it made. | [`Launcher.launch`](../../../src/sortyard/lane/worker.py#L1829), [`job_name`](../../../src/sortyard/lane/worker.py#L799) |
| **Look** `observe(stay)` | Nothing while the Job runs (it refreshes the token); once it has ended, exactly one outcome the state takes, or `@ended` with a route. | [`Launcher.observe`](../../../src/sortyard/lane/worker.py#L2096), [`outcome_of`](../../../src/sortyard/lane/worker.py#L1415) |
| **Outcome vocabulary** per state | `building`: built, no-change, capacity, missing-dependency; `fixing`: fixed, replied, unresolved, no-change, stuck, unrelated-failure, capacity, missing-dependency; `reviewing`: approved, findings, moved, capacity. | [`OUTCOMES`](../../../src/sortyard/lane/worker.py#L157) |
| **Collect before delete** | A Job is deleted only after every pod is final, every container's result is audited and every readable log line is kept. The exceptions are recorded: a pod that never started, and (doctrine R4, 2026-12-18; not yet built) log bytes provably gone at the source, kept as a source-gap record. | [`release`](../../../src/sortyard/lane/worker.py#L2314), [`collect_all`](../../../src/sortyard/lane/worker.py#L2397) |
| **Kept log** | Each dispatch's container logs, masked once, up to 2 MiB, with `complete` / `incomplete`. | [getItemLog](../../../spec/openapi.json#L18276) ([handler](../../../src/sortyard/api/handlers.py#L1780)); CLI `sortyard logs ITEM` |
| **Stay runs** | Each stay's detail as recorded, with provider and model shown on worker stays. | [listItemRuns](../../../spec/openapi.json#L17495) |
| **Harness choice per stage** | The provider, model and effort a workspace's stage runs on. | [getProviderConfig](../../../spec/openapi.json#L19586), [updateProviderConfig](../../../spec/openapi.json#L19751); read by [`chosen`](../../../src/sortyard/services/kernel.py#L352) |
| **Probe Job** | The lane's in-worker needs (`tool:`, `credential:`, `data:`) checked in a pod of the worker image (described on the [environment page](13-environment-and-workspace.md)). | [`WorkerProbe`](../../../src/sortyard/lane/worker.py#L2752) |

### The agent command contract (what a harness must do today)

This is the de facto adapter contract. It is not written down as one, and it is the thing
SORTYARD-336 would make explicit.

| Side | Rule | Where |
|---|---|---|
| In | An argv, from `providers.<name>` (with `{model}`, `{effort}`, `{stage}`) or `agents.<mode>`. | [`Provider`](../../../src/sortyard/lane/worker.py#L493), [`WorkerConfig`](../../../src/sortyard/lane/worker.py#L629) |
| In | The brief text on standard input, then (for a fix or a continued build) what earlier rounds changed, then the deadline line. | [`agent`](../../../src/sortyard/services/worker.py#L1464), [`_deadline_said`](../../../src/sortyard/services/worker.py#L1447) |
| In | Environment: `SORTYARD_LIMIT_SECONDS`, `SORTYARD_DEADLINE` (UTC), `SORTYARD_STATS_FILE`, `TRACEPARENT`; token and seal variables removed. | [`_agent_env`](../../../src/sortyard/services/worker.py#L348), [`_without_token`](../../../src/sortyard/services/worker.py#L310) |
| In | One model credential at most: an env variable of the kind's file name, or a read-only file at `credential-paths.<kind>`. | [`manifest`](../../../src/sortyard/lane/worker.py#L1095) |
| Out | The answer is what the command's own process writes to standard output, read through an attested socket; the last line is the JSON verdict, stuck, missing-dependency or capacity line. | [`AttestedOutput`](../../../src/sortyard/services/worker.py#L974) |
| Out | Exit 0 done; 124 stopped at its limit with its work committed and its own checks run; 75 out of capacity with `{"capacity":{"reset":…}}`. Anything else after the stop is "stopped at its limit" and its work is lost. | [`_run`](../../../src/sortyard/services/worker.py#L1072), [`_report`](../../../src/sortyard/services/worker.py#L1798), [`CAPACITY_STATUS`](../../../src/sortyard/services/worker.py#L244) |
| Out | Optional stats: one JSON object of whole numbers in `SORTYARD_STATS_FILE`. | [`_stats`](../../../src/sortyard/services/worker.py#L366) |
| Out | Commits on the checked-out branch; never a push (the `push` container pushes). | brief text, [`brief`](../../../src/sortyard/lane/worker.py#L864) |

The estate's `estate-agent` wrapper (Claude Code for build and fix, Codex for review) is the
one harness that meets this today. It lives in the estate repository, not here; its versions
and its sandbox are **Not verified** on this page (see [component 3](../components/03-runtime-harness.md)).

## Abstractions it depends on

| Contract | Provider today |
|---|---|
| A durable workflow that calls an owner with a stay's limit and accepts its outcome later, tagged with the dispatch | [Job orchestrator](04-job-orchestrator.md): [`register`](../../../src/sortyard/kernel/item.py#L117), [`Observer`](../../../src/sortyard/kernel/observer.py#L32) |
| An item's work: lane, repository, base, spec (latest input), scope, filed finding | [Task tracker](08-task-tracker.md): [`Items.spec`](../../../src/sortyard/kernel/store.py#L247), `work` in [`runtime.build`](../../../src/sortyard/lane/runtime.py#L281) |
| A credential pool that names one usable credential per stage run, marks exhaustion, and fetches a value by reference | [Credential manager](02-credential-manager.md): [`CredentialPool`](../../../src/sortyard/lane/worker.py#L571), [`ResolvingPool`](../../../src/sortyard/lane/worker.py#L593), [`credential_pool`](../../../src/sortyard/services/kernel.py#L363) |
| A Kubernetes namespace where it may create, read and delete Jobs, ConfigMaps and Secrets and read pod logs | [Infrastructure integrations](14-infrastructure-integrations.md): Role in [`kernel.yaml`](../../../charts/sortyard/templates/kernel.yaml#L79) |
| Short-lived GitHub tokens scoped to one repository, and their revocation | [Notifications and connectors](07-notifications-and-connectors.md): [`GitHub.token`](../../../src/sortyard/lane/github.py#L223), [`revoke`](../../../src/sortyard/lane/github.py#L226) |
| A per-item lock and a "stay still open" hold across processes | [Task tracker](08-task-tracker.md) storage: [`Items.serial`](../../../src/sortyard/kernel/store.py#L296), [`holding_open`](../../../src/sortyard/kernel/store.py#L284) |
| A lane's worker image by digest and its declared secrets | [Environment and workspace](13-environment-and-workspace.md): [`Lane`](../../../src/sortyard/kernel/capabilities.py#L241) |
| Recorders for push, report and credential use, bound to the stay's run | [Identity, policy and audit](09-identity-policy-audit.md): `credential_precedence.worker_acts`, `credential_uses` wired in [`assemble`](../../../src/sortyard/services/kernel.py#L416) |
| One redaction for logs | [Evidence and doctrine](10-evidence-and-doctrine.md): `redaction.masked`, passed as `mask` in [`assemble`](../../../src/sortyard/services/kernel.py#L416) |

## Mechanics

### Kubernetes objects of one Job

| Object | Name | Made by | Holds |
|---|---|---|---|
| Job | `sy-<24 hex>-<dispatch>`, failovers `-f1` … `-f16` | [`KubeJobs.launch`](../../../src/sortyard/lane/jobs.py#L417) | `backoffLimit: 0`, `activeDeadlineSeconds` = what is left of the stay's limit, pod finalizer `sortyard.dev/collect`, annotation `sortyard.io/chosen` (argv, provider, credential slot, start key) |
| ConfigMap | the Job's name | same | `brief.json` (1 MiB cap, [`CONFIGMAP`](../../../src/sortyard/lane/worker.py#L457)) |
| Secret | the Job's name | same | the GitHub token and every token a refresh replaced |
| Secret | `<job>-credential` | same | an immutable copy of the chosen credential value, labelled `sortyard.io/credential` ([`CREDENTIAL_LABEL`](../../../src/sortyard/lane/jobs.py#L147)) |

All of them carry an ownerReference to the Job. Labels: `sortyard.dev/item` (a hash of
tenant and item, [`item_label`](../../../src/sortyard/lane/worker.py#L804)), `sortyard.dev/dispatch`,
`sortyard.dev/stage`, `sortyard.dev/job`.

### Containers

| Container | Holds | Does | Result |
|---|---|---|---|
| `clone` (init) | token, start key, seal and verify volumes | bare clone to `state`, workspace clone to `/work/clone`, checks out the branch; writes the sealing key to the memory volumes | [`clone`](../../../src/sortyard/services/worker.py#L675) |
| `agent` | lane secrets, the one credential, seal volume; no token | refuses unsafe capabilities, checks the credential seal, unlinks the key, sets non-dumpable, no-new-privs, subreaper; runs the argv; kills every descendant; seals the sentinel | [`agent`](../../../src/sortyard/services/worker.py#L1464) |
| `witness` | start key; no token | writes the sealed use record to its own termination message the instant before `exec`; a failed `exec` retracts it | [`witness`](../../../src/sortyard/services/worker.py#L1397) |
| `push` | token, verify volume | waits for the sentinel, checks its digest, pushes from the bare clone with `--force-with-lease`, reports | [`push`](../../../src/sortyard/services/worker.py#L1777) |

Only `agent` has a security context ([`AGENT_SECURITY`](../../../src/sortyard/lane/worker.py#L177), set at
[line 1210](../../../src/sortyard/lane/worker.py#L1210)). The pod has `automountServiceAccountToken: false`.

### Data model

The harness runner writes:

- `sortyard.job_log`, `job_log_line`, `job_log_cursor`
  ([`0026_job_log.sql`](../../../charts/sortyard/migrations/0026_job_log.sql#L24)): one row per dispatch, its
  lines, and a per-Job, per-container cursor. `drained` lists the Jobs read to their end;
  `complete_at` and `incomplete` say how the log ended.
- through the stay's run ([migration 0004](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L49)): the
  recorded `detail` gets `provider` and `model` ([`record`](../../../src/sortyard/lane/runtime.py#L515)).
- Job attempt facts for traces (`trace_job`, migration 0027, through
  [`JobTraces`](../../../src/sortyard/lane/traces.py#L109)).
- audit entries for push, report and use, through the recorders above.

Nothing else is kept in the kernel's memory. A restarted kernel finds Jobs by name and label.

### Main path

```mermaid
sequenceDiagram
    participant WF as Item workflow
    participant L as Launcher
    participant K8s as Kubernetes
    participant C as clone
    participant A as agent
    participant W as witness
    participant P as push
    participant O as Observer
    WF->>L: owner step launch, stay limit
    L->>K8s: revoke and sweep earlier Jobs
    L->>K8s: create Job, brief ConfigMap, token Secret, credential copy
    L-->>WF: no outcome yet
    K8s->>C: start init container
    C->>C: bare clone, workspace clone, keys to memory volumes
    K8s->>A: start agent, witness, push
    A->>W: about to exec, keyed
    W->>W: seal use record to termination message
    A->>A: run argv, brief on stdin, until exit or limit
    A->>A: kill descendants, seal sentinel
    P->>P: check sentinel digest, push or read verdict
    P->>K8s: result as termination message
    O->>L: look at open stay
    L->>K8s: read status, revoke token
    L->>L: audit push, report, use
    L-->>O: outcome
    O->>WF: signal outcome with dispatch
```

### Time

The Job's deadline is the time left of the stay when the owner is called. The agent gets that
less [`PUSH_MARGIN`](../../../src/sortyard/lane/worker.py#L193) (300 s), or half of a short deadline
([`agent_seconds`](../../../src/sortyard/lane/worker.py#L809)), counted from the start of `clone`
([`_budget`](../../../src/sortyard/services/worker.py#L1122)). Its published deadline is 60 s earlier again
([`_deadline`](../../../src/sortyard/services/worker.py#L1436)). At the limit: SIGTERM, a grace of at most
60 s, SIGKILL ([`_stop`](../../../src/sortyard/services/worker.py#L1105)). On the shipped table a medium-risk
build has `1h` ([`item_states.toml`](../../../src/sortyard/kernel/item_states.toml#L323)).

### Outcome of an ended Job

```mermaid
flowchart TD
    E[Job ended] --> R{Job succeeded and push exit 0}
    R -- no --> F["@ended, route failure"]
    R -- yes --> M{outcome_of reads a result the state takes}
    M -- no --> X["@ended, route retry"]
    M -- yes --> V{review with findings}
    V -- yes --> WH[read whole result from kept log]
    WH --> S[scope split, fix-diff bound]
    V -- no --> C{capacity}
    S --> C
    C -- yes --> FO[failover to next credential or capacity wait]
    C -- no --> OUT[outcome to workflow]
```

Code: [`_observe`](../../../src/sortyard/lane/worker.py#L2110), [`_whole`](../../../src/sortyard/lane/worker.py#L2030),
[`scoped`](../../../src/sortyard/lane/worker.py#L1257), [`_failover`](../../../src/sortyard/lane/worker.py#L2473). A
review's termination message carries a packed result and the digest of the whole one; the
whole result is a base64 line in the `push` log ([`FULL_MARKER`](../../../src/sortyard/lane/worker.py#L204)),
so no finding is dropped at the 4 KiB message cap ([R9](../doctrine.md#r9-no-finding-is-dropped)).

### Failover

A `capacity` result on a stored credential marks it exhausted until the reset and, when another
credential of the provider's kinds is usable and at least [`MIN_RUN`](../../../src/sortyard/lane/worker.py#L196)
(120 s) is left, starts `<job>-f<n>` for the same dispatch, carrying the first Job's history,
read back from that Job's own Secret `<job>-history` (owned by the Job, mounted by none of its
containers; up to 1 MiB), never from its `sortyard.io/chosen` annotation, which with every other
annotation holds 256 KiB, less than a build's or fix's bounded rounds can take.
A Job on a stage run's resolved credential never moves to another: it waits. Up to
[`FAILOVERS`](../../../src/sortyard/lane/worker.py#L456) (16) hand-offs.

### Collection and deletion

[`sweep`](../../../src/sortyard/lane/worker.py#L2294) runs on every later launch and look and at the item's
end: it revokes each earlier Job's tokens, then puts each to [`release`](../../../src/sortyard/lane/worker.py#L2314).
`release` reads results fresh ([`KubeJobs.results`](../../../src/sortyard/lane/jobs.py#L471)), audits them, asks
the log collector whether every pod's log was read to its end ([`final_read`](../../../src/sortyard/lane/joblog.py#L271)),
and only then calls [`delete_collected`](../../../src/sortyard/lane/jobs.py#L613), which lifts the finalizer
from exactly the pod versions read ([`_release`](../../../src/sortyard/lane/jobs.py#L636)). The item's end
retries until every Job is collected and escalates once after 900 s
([`CLEANUP_ESCALATE_AFTER`](../../../src/sortyard/lane/runtime.py#L149)).

## Intended use

- **The job orchestrator** calls it as the `executor` and `reviewer` owners and polls it as
  their looks; nothing else launches build, fix or review Jobs.
- **Operators** read a dispatch's log (getItemLog, `sortyard logs ITEM`), a stay's provider and
  model (listItemRuns), and set the harness per stage (updateProviderConfig, admin only).
- **Lead agents** read the same log when an item escalates, to judge a stuck or failed round.
- **The preflight** uses its probe Job to test in-worker needs before a build.

## Doctrine it carries

- [R1](../doctrine.md#r1-one-credential-one-place): the agent's environment is assembled in one
  place; with a model credential chosen, every other model source is dropped
  ([`may_pass`](../../../src/sortyard/lane/worker.py#L759), [`manifest`](../../../src/sortyard/lane/worker.py#L1095)).
- [R2](../doctrine.md#r2-use-is-evidence-not-inference): use is the witness's sealed record only
  ([`use_record`](../../../src/sortyard/lane/worker.py#L1607)); SORTYARD-285 (In Progress) closes the window
  between `exec` and the witness's write.
- [R3](../doctrine.md#r3-fenced-writes): the Job runs on an immutable copy of the value it was chosen
  on, copied into its own Secret at launch ([`manifest`](../../../src/sortyard/lane/worker.py#L1132)),
  so a later rotation does not reach it. A choice made by an earlier release carries seal
  fields instead, and its Job refuses to start if the seal changed
  ([`_check_seal`](../../../src/sortyard/services/worker.py#L315)).
- [R4](../doctrine.md#r4-collect-before-delete): `release` is the only delete.
- [R5](../doctrine.md#r5-work-is-never-discarded): exit 124 and stuck fixes are pushed; a
  force-stopped run is recorded lost ([`_report`](../../../src/sortyard/services/worker.py#L1798)).
- [R6](../doctrine.md#r6-real-time): a UTC deadline in the environment and the brief.
- [R8](../doctrine.md#r8-findings-are-data): findings, history and continued work are marked as
  data in the brief ([`FINDINGS_AS_DATA`](../../../src/sortyard/lane/worker.py#L848),
  [`_continued`](../../../src/sortyard/services/worker.py#L747)).
- [R9](../doctrine.md#r9-no-finding-is-dropped): the whole review result travels in the kept log.
- [R10](../doctrine.md#r10-the-agent-cant-change-what-judges-it): sealing key in memory, read-only
  root, process hardening before `exec` ([`_privileged`](../../../src/sortyard/services/worker.py#L879)).

## Failure modes and how they show

Console column: the console reads the same API fields; how it renders each case was **Not
verified**. The board column is the Plane board; the runner writes nothing there.

| Failure | API | Board |
|---|---|---|
| No command for the stage, or a provider template renders none | stay outcome `unrunnable`; the stored `detail.finding` names the config key ([`_launch`](../../../src/sortyard/lane/worker.py#L1839)), but listItemRuns serves it as "withheld (not a form the CI adapter writes)" ([`_finding`](../../../src/sortyard/api/handlers.py#L1944)); where an operator reads the raw text: **Not verified** | none |
| Stage run resolved to no usable credential | `unrunnable` with `detail.unresolved` {stage, step, why} ([`Unresolved`](../../../src/sortyard/lane/worker.py#L606)) | none |
| Every credential of the stage out of capacity | `capacity` then a wait on need `model-capacity`; one escalation Event per lane and reset ([`record`](../../../src/sortyard/lane/runtime.py#L515)); how asks list it: **Not verified** | none |
| Job ended with no readable result (failed pod, message cut) | `@ended` with `reason` naming exit statuses and size, "not JSON: cut short?"; stay ends at once by the table's default | none |
| Credential rewritten between choice and pod start, on a choice made by an earlier release (one that carries seal fields) | failed result "the stored credential this Job was chosen on was written again or removed" ([`_check_seal`](../../../src/sortyard/services/worker.py#L315)); no `ran`, no use recorded. A current choice runs on its own immutable copy, so a rotation after selection does not fail it ([`manifest`](../../../src/sortyard/lane/worker.py#L1132)) | none |
| Agent killed after its grace | failed result "its work is lost: the credential guard did not run"; `timeout: true` | none |
| Sentinel forged or missing | failed result "the agent-ended sentinel was not written by the worker's entry point" ([`_sealed`](../../../src/sortyard/services/worker.py#L1562)) | none |
| Agent's entry point killed (out of memory) after the launch, in a Job with a witness (one on a stored credential), with no sentinel there when its connection to the witness ends | the witness leaves an unsealed sentinel, so push ends within seconds: failed result "the agent ended without a result, probably killed"; a build's or fix's work is lost, because without a sealed result push cannot verify that the credential guard passed; the use record stands. A sentinel sealed before the kill is never replaced and is read as usual. Without a witness, push waits until the Job's deadline | none |
| Review whole result unreadable | `result-unreadable` (or `unanswered-after-fix` / `unrunnable` on older tables) with the cause; a person decides (the table routes it to a person; whether listProjectAsks lists it: **Not verified**) | none |
| A Job's `push` container ended, its message names a whole result and its log reads empty | read again until 15 minutes after the container's `finishedAt`, then that result is recorded unavailable and the Job is collected, once every other container's log was read too; a read of any container's log that fails or is refused is tried again without limit | none |
| Pod gone before its log was read | getItemLog `incomplete: true` | none |
| Job not collectable at item end past 900 s | escalation Event `job_collection_pending` or `job_cleanup_refused` | none |
| Token revocation fails at launch | the launch raises; the owner step is retried by the engine (docstring of [`lane/worker.py`](../../../src/sortyard/lane/worker.py#L1)) | none |

## A command's Job

A command item's Job (sy-command-runs, [`command_run`](../../../src/sortyard/services/command_run.py))
is a worker Job with no agent: the same user, resource limits, network policy and masking, no
brief in the command's container, and in its environment the secrets the spec names and no other.
A secret that reads, or is named as, a model credential, a repository token or another credential
of Sortyard's own makes no Job (`command_may_have`): the chart names every Secret the release
itself reads, the GitHub Apps' keys first, in the worker configuration (`own-secrets`), and with no
such list a command is given no Secret.

A key that is the project's own, such as the model key its program calls Gemini with, is marked in
the lane file: `commands = true` on its `[[secrets]]` entry. It may then be named for a model
credential, and only commands that name it get it: no build, fix or review Job does. Everything else
is refused as before, and so is a marked entry that reads a Secret and key any lane's agents, a
provider template or a stored credential reads, under any name (`agents_read`), or that is called
by one of the agents' own variables (`OPENAI_API_KEY`, say: give it another name).

`clone` checks out the recorded commit, then makes this
try's own branch for the results, `sortyard-results-<item>-<8 random hex digits>`, at that commit,
and pushes one empty commit, "Run started", to it, which names the try and a random value: both
creating and updating it are proven by git's own report that the push did so (up to date is no
proof), and without either the command never starts.

The Job's own deadline is the spec's limit. The command is stopped just before it (SIGTERM, then
SIGKILL; a tenth of the limit is kept for that, a minute at most). That time is counted from the
start of `clone`, so when the pod waited long for a node or its images the deadline comes first: the
command is then killed at once, and has reached its limit whatever its exit code, unless it had
ended by itself before its container was told to end. Which came first is the kernel's own order of
the two, however late the worker looks. The
pod has 15 minutes beyond the deadline to end in: `push` goes on through the notice to end, and its
report counts though the Job has failed (its container killed whole, or its deadline passed).
Nothing is promised for the results of a withdrawn command: its token is revoked at once, as any
worker Job's. How a command ended and its results branch are kept as a `report` on the item's
history.

The secrets' values never leave the pod: they are replaced in the output before any of it is
printed or kept, encoded forms too. `push`, which runs nothing of the repository, is given the same
secrets by the same Secret references, only to keep them out of the results and the log. It reads
them under fixed names, `SORTYARD_CHECK_SECRET_0`, `_1` and so on in the spec's order, never the
lane's own, which could be one Python or git obeys (PYTHONPATH); with one missing, the results are
not kept. It passes them on to no program it starts, git included. `clone` is given none. No
container writes them to a file. A secret changed while the pod starts may differ between the two
containers.

`push` then commits the results folder, whatever the exit code, on top of "Run started" and
pushes it to the branch `clone` made, with a lease on that tip (or on the last snapshot, below), or, when that is refused, to one
new branch, the same name with `-r` added. With both refused the item stops at a decision that says
the results were not kept, and the log says why. Sortyard never deletes a results branch: after a
run that left a missing or empty folder, and had none handed on, it is still at "Run
started", and the item names none. At most 50 MB is pushed, the smallest files first. Links, files
over that and files holding a credential are left out. What `push` says and reports holds no file's
name and no error's text: only fixed sentences, the exit code, the time, the results branch and
commit, and how many files were left out by why (size, credential, not a regular file, cannot be
read). The results commit's message alone names them, every one left out for its size, each as a
JSON string, so no two files share a name; a name that holds a credential is not given, and a
message that would still hold one names no file, or is empty when it would hold one even so.
The log's first 768 KiB is printed as it comes and its last 512 KiB at the end, counted as the text
the kept log stores and with the time Kubernetes gives before each line, so neither the kept log's
cap nor the cap of one read of a container's log cuts the end off. `command` keeps that end in its
own memory. For a container killed whole, `push` prints it from files in the memory-backed volume,
and only the pieces there that `command` sealed.

**The results are saved while the command runs** (sy-command-snapshots). Every 15 minutes `push`
saves the results folder to the try's branch as it does at the end: the same code, checks (R5) and
50 MB. So a run whose machine dies loses about fifteen minutes. Each snapshot takes the place of the
one before it, and the results take the place of the last: the branch is "Run started" with at most
one commit on it, moved with a lease on the commit this Job put there. Where a repository's rules
refuse a push that replaces a commit, only the first snapshot is saved and the results go to the
`-r` branch. A snapshot that finds nothing new, fails, or is not done when the next is due or the
command ends is skipped and said in the log of `push`, in fixed words; the command and its end never
wait for it. One the remote refused counts for nothing at the end: a run that then leaves no results
folder pushes nothing, as if no snapshot had been tried. One that was stopped, or got no answer, may
still reach the branch, so the end pushes even an empty folder in its place. When the results could not be kept at the end, the last snapshot is still on the branch
`clone` made, and a restart begins with it.

A file the command is writing at that moment may be saved half written. A program that wants to go
on from its files writes them line by line (and, when it starts, passes over a last line that is not
whole), or writes a new file and renames it into place. A file that ends in the beginning of one of
the command's secrets is left out, as one that holds it all is.

**A restart goes on from the results** (sy-command-restart-from-results). A person's `restart` goes
on from the results of the try before it. The kernel puts that try's results branch and commit in
the brief: the ones its report names or, for a try that died without one, the branch its `clone`
named in its termination message, as it is now. `clone` puts the results folder found there into the
checkout, byte for byte (modes too, times not), before the command starts, and into the "Run
started" commit of the new try's own branch, so nothing is lost when that try dies before it pushes.
A try that made no branch is passed over for the one before it, and a results folder a try removed is
not there for the next one either. When the try's Job had more than one pod, its results are those of
the pod whose report the item's outcome was read from (marked `selected` in the item's history); when
none is marked and more than one names results, the command does not start and a person decides.
A try whose pod is lost hands on its last snapshot (below). What the files mean is the program's: Sortyard
reads nothing in them, and a program that finds nothing in its folder starts from the beginning.

The branch of a try that never reported is taken only as its `clone` opened it or with the one commit
its `push` puts on that, and only with regular files in the results folder: with anything else on it,
a link above all, the command does not start. Nor does it when the results of any try hold a
credential (R5): `clone`, given the command's secrets for this alone and only when there are earlier
results, checks each file and name as `push` does, before anything of them is on the new branch. What
the commit the command runs at has itself is not asked about. When files were left out of the results it goes on
from, the log of `clone` says how many and the command reads the number in
`SORTYARD_EARLIER_LEFT_OUT`, so that it does not take a part for the whole; with none left out the
variable is not set.

When that branch cannot be read (deleted, moved, or no answer) or is not taken, or the Job before it
is still there with nothing known of its results, the command does not start, and the item stops at a
decision that says so and why. A Job that reaches its limit, or whose pod is told to end, while
`clone` is still at work stops at a decision that says that instead. Neither is said when another pod
of the same Job got past its `clone`: the command ran there, or may have. `restart` tries again;
`restart` with `fresh: true` (requestItemChange) starts without earlier results, and later restarts
do not go back past it.

## Built vs designed

**Built** (all code above): one Job per dispatch with four containers, attested answer, sealed
sentinel, witness use record, lease-guarded push, capacity failover, collect-before-delete, the
kept log, probe Jobs.

**Known gaps in what is built:**

- No container resource requests or limits on worker Jobs; no NetworkPolicy from this repo
  (see [environment page](13-environment-and-workspace.md)).
- No stop, pause or steer call: a Job ends by finishing, by its deadline, or by deletion under
  R4. Steering is designed (SORTYARD-301, Backlog; [`steering-in-flight.md`](../../decisions/steering-in-flight.md)).
- Stale text in code: the [`use_record`](../../../src/sortyard/lane/worker.py#L1607) docstring and
  [`result_line`](../../../src/sortyard/lane/jobs.py#L233) still say the use record is push's first line (it is
  the witness's message); [`values.yaml`](../../../charts/sortyard/values.yaml#L290) says `ttlSeconds` keeps
  finished Jobs (only probe Jobs use it).
- Review agents cannot run the test suite in their sandbox (SORTYARD-287, Backlog); a refused
  review prompt has no outcome of its own (SORTYARD-288, Backlog).
- A Job's spec and its worker image do not come from one release (SORTYARD-291, Backlog).

**Designed only: the harness adapter contract (SORTYARD-336, Backlog).** From the owner's
roadmap note (meta-harness `projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`,
"Pluggable harnesses"), any harness (Claude Code, Codex, pi, others) plugs in through one
contract that:

1. starts with a brief and a layered workspace ([environment page](13-environment-and-workspace.md),
   SORTYARD-303) and **streams progress events** (today: log lines and trace spans only);
2. stops on a deadline **or a signal**, with defined exit semantics, so a stopped run's work is
   kept (R5; today exit 124 is the estate wrapper's private convention);
3. **declares the credentials it needs and how it reads them** (env variable, mounted file such
   as Codex's `auth.json`, API key); today that is `credentials` and `credential-paths` in a
   provider template;
4. **reports usage in one shape**, so [budget](11-budget-and-capacity.md) works across harnesses
   (today: `agent-stats.json`, optional);
5. runs in an environment per harness and job class (SORTYARD-294), not one shared image.

The note says the contract carries R2, R5 and R10, so a harness that meets it meets them
without a separate security review each. It is followed by SORTYARD-337 (provider kinds:
subscription, API key, gateway; Backlog), which depends on it. No API operation, served or
design, exists for harness adapters in `spec/openapi.json`.

**Credential note.** The owner's policy: a harness on a subscription credential (`byos/claude`,
`byos/codex`) runs that subscription's own client in the Job, talking to the provider
directly, never through a proxy. The runner does not enforce this: it runs the command the
deployment's provider template renders ([`choice`](../../../src/sortyard/lane/worker.py#L1767)),
and a template can pass endpoint settings to it. **Not verified** whether deployed templates
comply. Gateways are the API-key path ([model-provider
gateway](01-model-provider-gateway.md)). Whether a given use fits a provider's terms is for the
owner: **Owner to confirm** against
[Anthropic consumer terms](https://www.anthropic.com/legal/consumer-terms),
[Anthropic commercial terms](https://www.anthropic.com/legal/commercial-terms) and
[OpenAI terms of use](https://openai.com/policies/terms-of-use/).

**Older model, not this path.** The served operations
[getStageRunContextPacket](../../../spec/openapi.json#L4652) and
[submitStageRunResult](../../../spec/openapi.json#L4731) belong to the older Task and StageRun
document model; the kernel's Jobs do not call them. `services/context_assembler.py` is a stub.

## Standing alone

Given its dependencies, the harness runner could be offered as a **sandboxed agent job
service**: "run this argv with this brief against this repository branch, under this limit, on
this credential; give me back a sealed outcome, a pushed head, a use record and a kept log".

It would need from outside: something that calls it with a dispatch number and a limit and
polls it (any durable scheduler would do, not only Temporal); a source of short-lived,
repository-scoped git tokens and their revocation; a credential pool that hands it exactly one
value by reference; a Kubernetes namespace with the Role above; a Postgres for the kept log; a
worker image that contains `sortyard-worker` and the harness.

It could expose: `launch` and `observe` as two calls keyed by (tenant, item, dispatch); the
outcome vocabulary; getItemLog-style log reads; the use record and push/report facts as audit
events. The coupling that would have to be cut: the brief is built from Sortyard's item, spec,
findings and history shapes ([`brief`](../../../src/sortyard/lane/worker.py#L864)), and the outcome
vocabulary is keyed to the shipped table's state names ([`MODES`](../../../src/sortyard/lane/worker.py#L151)).
