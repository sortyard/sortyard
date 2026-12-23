# Environment provisioning and workspace persistence

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [14. Environment provisioning](../components/14-environment-provisioning.md), [6. Layered persistence](../components/06-layered-persistence.md)
**State:** partial. Built: one worker image per lane, needs declared in lane files and proven by
probes, a fixed sandbox shape, and a per-Job workspace (checkout plus brief). Designed only:
environments as definitions (SORTYARD-294), layered workspaces (SORTYARD-303 to 306), per-harness
environments (SORTYARD-336). All Backlog.

This subsystem answers two questions for each Job: what box does it run in (image, tools,
secrets, services, sandbox), and what files does it see (the repository checkout, the brief,
what earlier rounds left). Today the box is the lane's one worker image with a security context
written in code, and the file view is a fresh clone plus one brief; nothing persists between
Jobs except what was pushed to the item's branch. The design direction is to make both of these
versioned definitions pinned per item. Terms: [lane, need](../concepts.md#work),
[worker image](../concepts.md#operating), [layer](../concepts.md#platform-vocabulary).

## Boundary

Inside:

- the lane capability file's environment half: `worker_image` by digest, declared secrets,
  services, defaults, and the in-worker need kinds `tool:`, `credential:`, `data:`
  ([`kernel/capabilities.py`](../../../src/sortyard/kernel/capabilities.py#L1));
- needs probing: the planning stage and preflight owners, capability-gap items, probe Jobs
  ([`kernel/preflight.py`](../../../src/sortyard/kernel/preflight.py#L201), [`probes`](../../../src/sortyard/lane/worker.py#L2605),
  [`WorkerProbe`](../../../src/sortyard/lane/worker.py#L2752), [`probe`](../../../src/sortyard/services/worker.py#L1933));
- the pod's sandbox shape and volumes as [`manifest`](../../../src/sortyard/lane/worker.py#L1095) writes them;
- the workspace: the checkout ([`clone`](../../../src/sortyard/services/worker.py#L675)), the brief as the
  job's context ([`brief`](../../../src/sortyard/lane/worker.py#L864)), and what a Job carries forward
  (the pushed branch, round history).

Outside:

- creating, observing and deleting the Job, sealing and pushing: [harness runner](03-harness-runner.md);
- when the planning and waiting stays run and how a gap's closing moves the item:
  [job orchestrator](04-job-orchestrator.md);
- the credential values a Job is given: [credential manager](02-credential-manager.md);
- versioning and pinning of definitions (state table, dependency set; later environment and
  layer stack): [definitions registry](12-definitions-registry.md);
- building and publishing images, the cluster, network policy objects:
  [infrastructure integrations](14-infrastructure-integrations.md);
- the item's spec and inputs: [task tracker](08-task-tracker.md);
- R10 as a rule and its gap table: [evidence and doctrine](10-evidence-and-doctrine.md).

## Abstractions it provides

| Contract | What it promises | Where |
|---|---|---|
| **Lane environment** | One worker image by digest (equal to the CI image unless `ci = "checks"`), the only secrets and services a lane's Jobs may get, and no optional credentials. | [`Lane`](../../../src/sortyard/kernel/capabilities.py#L241), [`load`](../../../src/sortyard/kernel/capabilities.py#L344), [`lane_example.toml`](../../../src/sortyard/kernel/lane_example.toml) |
| **Need check** | A need the lane does not declare is refused; in-worker needs are declared by naming them. | [`Lane.declares`](../../../src/sortyard/kernel/capabilities.py#L262), [`Lane.check`](../../../src/sortyard/kernel/capabilities.py#L268), [`IN_WORKER`](../../../src/sortyard/kernel/capabilities.py#L50) |
| **Probes** | Every need is exercised before a build: `repository` (GitHub), `secret` (metadata only, or a stored credential standing in), `service` (HTTP GET under 500), `worker-image` (every container would run the lane's digest), `runner-pool`, and one probe Job for all in-worker needs. | [`probes`](../../../src/sortyard/lane/worker.py#L2605), [`runner_pool_probe`](../../../src/sortyard/services/kernel.py#L316), [`Preflight._batched`](../../../src/sortyard/kernel/preflight.py#L275) |
| **Probe Job** | Runs `sortyard-worker probe` in the agent's image and environment (lane secrets, the build's provider secrets and stored credential, by reference, made optional), no token, no init container, 300 s deadline, a TTL, no finalizer. Reports only whether a program is on `PATH`, a variable is set, a path is readable. | [`probe_manifest`](../../../src/sortyard/lane/worker.py#L2705), [`PROBE_DEADLINE`](../../../src/sortyard/lane/worker.py#L2664) |
| **Gap item** | A failed need opens (or links to) one capability-gap item per lane and need, for the lane's resolver; the item waits; closing it sends every linked item back to planning. | [`GapRegistry`](../../../src/sortyard/kernel/preflight.py#L163), [`PgGapRegistry`](../../../src/sortyard/kernel/store.py#L446) |
| **Need found during work** | A build or fix may end with `missing-dependency` naming a need; nothing is pushed and the item waits on a gap item for it. | [`MISSING_RULE`](../../../src/sortyard/lane/worker.py#L142), [`_report`](../../../src/sortyard/services/worker.py#L1798) |
| **Workspace** | A clean clone of the item's branch per Job: continuing pushed work for a build, the branch head for a fix, the reviewed commit detached for a review; git identity set; no hard links to the bare clone. | [`clone`](../../../src/sortyard/services/worker.py#L675) |
| **Job context** | The brief: item, repository, branches, deadline rule, spec, filed finding, doctrine, steps, person direction, scope, findings, check output, round history, review instructions; then what earlier rounds changed. | [`brief`](../../../src/sortyard/lane/worker.py#L864), [`_continued`](../../../src/sortyard/services/worker.py#L747), [`_changes`](../../../src/sortyard/services/worker.py#L786) |

API: there is no served or design operation for environments, layers or workspaces in
`spec/openapi.json`. Probe results and gaps reach people through the item:
[getItem](../../../spec/openapi.json#L16956), [listItemRuns](../../../spec/openapi.json#L17495) (the planning
and waiting stays' detail). The lane CRUD operations ([listLanes](../../../spec/openapi.json#L13550) and siblings) are
served but write a lane document store the kernel does not read: lanes come from mounted files
(`SORTYARD_LANES_DIR`, [`kernel.lanes`](../../../charts/sortyard/templates/kernel.yaml#L35)).

## Abstractions it depends on

| Contract | Provider today |
|---|---|
| Launch a Job from a manifest, read its status and termination message | [Harness runner](03-harness-runner.md): the jobs port [`Jobs`](../../../src/sortyard/lane/jobs.py#L150) |
| A stay that calls the planner, waits on a need with a limit, and returns to planning when the gap closes | [Job orchestrator](04-job-orchestrator.md): states `planning`, `waiting` in [`item_states.toml`](../../../src/sortyard/kernel/item_states.toml#L304) |
| A stored credential to stand in for a lane secret, and its value by reference | [Credential manager](02-credential-manager.md): [`CredentialPool`](../../../src/sortyard/lane/worker.py#L571), [`chosen_value`](../../../src/sortyard/lane/worker.py#L2678) |
| Repository-scoped git tokens and the remote | [Notifications and connectors](07-notifications-and-connectors.md): [`GitHub.token`](../../../src/sortyard/lane/github.py#L223) |
| An image registry and a cluster that pulls by digest | [Infrastructure integrations](14-infrastructure-integrations.md); the estate worker image (SY-DEC-044, [Operations](../operations.md#the-worker-image)) |
| Versioned, pinned definitions | [Definitions registry](12-definitions-registry.md): the dependency-set key in every pin, which [`resolve`](../../../src/sortyard/definitions.py#L491) always fills with the lane-file default (0023's adoptable kind is earlier support; [`with_set`](../../../src/sortyard/kernel/capabilities.py#L513) has no caller outside tests) |

## Mechanics

### Data model

| Table | Migration | Holds |
|---|---|---|
| `capability_gap` | [0004](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L58) | one gap per lane and need, at most one open (unique index) |
| `capability_gap_item` | [0004](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L76) | which items wait on which gap |
| `probe_result` | [0004](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L88) | every probe result per dispatch and need; a retried step replaces it |
| `item_spec.needs` | [0004](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L11) | the needs the item listed at admission |
| `workflow` kind `dependency-set` | [0023](../../../charts/sortyard/migrations/0023_dependency_sets.sql#L11) | earlier support: 0023 widened the store's kind check so a lane's defaults, repositories, secrets, services and check-limit could be adopted as a definition. Today no row of this kind is written or read: adoption returns 422 ([`adopt_definition_version`](../../../src/sortyard/api/definitions.py#L118), [`LANE_FILE_ONLY`](../../../src/sortyard/definitions.py#L62)) and [`resolve`](../../../src/sortyard/definitions.py#L491) returns the default. The lane file is the only source |

The workspace itself is not stored: `/work`, the state volume and scratch are `emptyDir`
volumes that go with the pod. What survives a Job is the pushed branch `sy/<item>@a<admission>` (or the one the item last pushed to), the
stay's recorded detail (findings, history), and the kept log.

### The pod's environment, as `manifest` builds it

| Volume | Kind | Mounted in | Purpose |
|---|---|---|---|
| `brief` | ConfigMap | all | `brief.json`, read-only, at [`BRIEF_DIR`](../../../src/sortyard/lane/worker.py#L166) |
| `work` | emptyDir (disk) | all | `/work`: the workspace clone, sentinel, stats file, socket ([`WORK_DIR`](../../../src/sortyard/lane/worker.py#L168)) |
| `state` | emptyDir (disk) | clone, push | bare clone and `state.json`, out of the agent's reach |
| `github` | Secret | clone, push | the Job's token |
| `seal`, `verify` | emptyDir, `medium: Memory`, 1 Mi | clone and agent; clone and push | the sealing key, never on disk ([line 1232](../../../src/sortyard/lane/worker.py#L1232)) |
| `script` | emptyDir, `medium: Memory`, 4 Mi | agent, for a script run's draft only | the script while it runs, never on disk (`SCRIPT_DIR`) |
| `tmp`, `var-tmp` | emptyDir | agent | scratch on a read-only root ([`SCRATCH`](../../../src/sortyard/lane/worker.py#L176)) |
| `credential` | Secret `<job>-credential` | agent | a file-kind credential, read-only, when the provider mounts one |

Security: only `agent` gets [`AGENT_SECURITY`](../../../src/sortyard/lane/worker.py#L177) (`runAsNonRoot`,
`readOnlyRootFilesystem`, `allowPrivilegeEscalation: false`). No `runAsUser`, seccomp,
AppArmor, capability drop or resource limits are set on any worker container, and no
NetworkPolicy is rendered for worker Jobs by this chart. The image runs as uid 10001
([`Dockerfile`](../../../Dockerfile#L37)). Inside, the entry point refuses `CAP_SYS_PTRACE`,
`CAP_SYS_ADMIN` and `CAP_DAC_READ_SEARCH` ([`UNSAFE_CAPABILITIES`](../../../src/sortyard/services/worker.py#L279))
and sets no-new-privileges before the agent runs.

**The image.** Every container of every Job on a lane runs `lane.worker_image.reference`
([`container`](../../../src/sortyard/lane/worker.py#L1194)). The Sortyard image has Python, git and
`sortyard-worker` and no agent CLI ([`Dockerfile`](../../../Dockerfile#L18)). The estate builds the image
lanes actually run (Node, Claude Code, Codex, helm, Postgres 16, the estate wrapper and
sandbox) in another repository; its contents are **Not verified** here (see
[component 14](../components/14-environment-provisioning.md)).

### Needs, from admission to a build

```mermaid
sequenceDiagram
    participant WF as Item workflow
    participant PL as Planner
    participant PR as Probes
    participant PJ as Probe Job
    participant G as Gap registry
    participant LJ as Build Job
    WF->>PL: planning stay
    PL->>PL: lane defaults, item needs, needs found earlier
    alt a need the lane file does not declare
        PL-->>WF: unknown-need, a person decides
    else all declared
        PL->>PR: one probe per need
        PR->>PJ: tool, credential, data needs in one Job
        PJ-->>PR: passed and output per need
        alt a probe failed
            PL->>G: open or link gap item for resolver
            PL-->>WF: gap, item waits
            G-->>WF: gap closed, back to planning
        else all passed
            PL-->>WF: ready or prerequisite, item queues
        end
    end
    WF->>LJ: building stay
    LJ-->>WF: missing-dependency, need, output
    WF->>G: wait on a gap for that need
```

Code: [`Planner.plan`](../../../src/sortyard/kernel/preflight.py#L525), [`WorkerProbe.many`](../../../src/sortyard/lane/worker.py#L2798)
(waits at most [`PROBE_WAIT`](../../../src/sortyard/lane/worker.py#L2668), 40 s, under the 60 s step
timeout; a retried step reads the same Job), [`outcome_of`](../../../src/sortyard/lane/worker.py#L1415) for
`missing-dependency` (the need must parse as a lane need kind, else it is no outcome).

### The workspace of one Job

```mermaid
flowchart TD
    B[brief.json in ConfigMap] --> AG[agent stdin]
    O[remote branch sortyard/item] --> BC[bare clone in state volume]
    BC --> W[workspace clone in /work/clone]
    W -->|build, branch ahead of base| CONT[continue pushed work plus commit list]
    W -->|build, restart or no branch| BASE[start at base]
    W -->|fix| HEAD[branch head plus earlier rounds' diffstat]
    W -->|review| DET[reviewed commit, detached]
    CONT --> AG
    BASE --> AG
    HEAD --> AG
    DET --> AG
    AG -->|commits| W
    W -->|fetched as data, no token| BC
    BC -->|push with lease| O
```

The brief is built from the item's latest inputs ([`Items.spec`](../../../src/sortyard/kernel/store.py#L247)
reads the latest `item_input` version), so an amended spec reaches the next Job. A build or fix sees
the round history only on states whose table sends it (on the shipped table: building, fixing
and fixing-checks), as data; a fix also gets each round's diffs, and a build sees earlier work
otherwise only through the branch it continues. When the brief would exceed the ConfigMap's 1 MiB, check
output is replaced by a marker ([`CONFIGMAP`](../../../src/sortyard/lane/worker.py#L457)). Layer by layer
against the vision, see the table in [component 6](../components/06-layered-persistence.md).

## Intended use

- **The planner and preflight** use probes so no build starts in a box that lacks what the
  item needs.
- **Lane resolvers** (a person or the platform lane) answer gap items by changing the lane
  file, the image or the cluster.
- **The harness runner** relies on the pod shape and the workspace being the same for every Job.
- **The owner** adds a repository's own agent layer through the onboarding checklist today
  ([Operations](../operations.md#onboarding-a-new-repository)); the designs below make it data.

## Doctrine it carries

- [R1](../doctrine.md#r1-one-credential-one-place): no environment source is a credential source;
  a lane's model secrets are dropped when a stored credential is chosen
  ([`manifest`](../../../src/sortyard/lane/worker.py#L1095)); a probe reports only whether a variable is set.
- [R5](../doctrine.md#r5-work-is-never-discarded): the pushed branch is the only persisted
  workspace, and the next build continues it (SY-DEC-037).
- [R8](../doctrine.md#r8-findings-are-data): continued commits, history and findings enter the
  workspace marked as data.
- [R10](../doctrine.md#r10-the-agent-cant-change-what-judges-it): read-only root, memory-backed
  key, the bare clone and verify key out of the agent's mounts. Open: AppArmor (the estate's
  profile is unconfined plus `userns`, per the doctrine page), security contexts on
  `clone`/`push`/`witness`, Codex's `auth.json` on the disk-backed workspace.

## Failure modes and how they show

How the console renders these is **Not verified**; nothing is written to the Plane board.

| Failure | API | Board |
|---|---|---|
| Item lists a need the lane does not declare | planning answers `unknown-need`; a decision with options add-to-set, re-scope, proceed, withdraw ([`UNKNOWN_OPTIONS`](../../../src/sortyard/kernel/preflight.py#L466)); whether listProjectAsks lists it: **Not verified** | none |
| A probe fails (secret missing, tool not on `PATH`, service 5xx) | stay outcome `gap`; item in `waiting` with the need and probe output; gap item for the lane's resolver | none |
| Probe Job does not finish in 40 s, or reports nothing | that need fails with "did not finish" / "ended … without reporting (is sortyard-worker in <image>?)" | none |
| Worker image not pinned by digest | `worker-image` probe fails ("a worker would run …, not the lane's digest") | none |
| Agent finds a need mid-work | outcome `missing-dependency` with `need` and `output`; nothing pushed | none |
| Brief too large | check output replaced by "check output left out: it did not fit the brief's ConfigMap" | none |
| Clone fails (branch missing for a fix, reviewed commit unreadable) | `clone` fails; pod fails; `@ended`, failure route (harness runner) | none |
| Image lacks the agent command | the agent container logs "the agent command could not be run" and leaves an unsealed sentinel; push reports the failed result "the agent-ended sentinel was not written by the worker's entry point"; `@ended` | none |

## Built vs designed

**Built:** lane files with one worker image, the need kinds and probes, probe Jobs, gap items,
`missing-dependency`, the dependency-set kind as a pinned key that always resolves to the lane
file (adoption refused with 422; 0023's stored versions are earlier support, not read), the
fixed sandbox shape, the workspace and brief as above.

**Designed only:**

1. **Environments per job class** (SORTYARD-294, Backlog;
   [`environments-per-job-class.md`](../../decisions/environments-per-job-class.md)). A registry kind
   `environment` with four fields: `toolchain` (tool and data needs, never credentials),
   `services` (runtime reach), `network` (rendered as a NetworkPolicy on the pod's labels),
   `sandbox-profile` (merged onto `AGENT_SECURITY`, which stays an invariant floor that can only
   tighten). Adopted per workspace or project, pinned per item, composed in `manifest`; the
   worker image stays the base. The first slice selects per lane scope, not per mode.
2. **Layered persistence** (SORTYARD-303, Backlog;
   [`layered-persistence.md`](../../decisions/layered-persistence.md)). A `layer-stack` registry kind
   pinned per item, composed by the context assembler (today a 21-line stub,
   [`context_assembler.py`](../../../src/sortyard/services/context_assembler.py#L1)) into one tree: org,
   project agent, job class, workflow phase, item (read-only), repo working tree and scratch
   (writable). Layer 6 is saved as the Job's artifact; scratch is discarded; a lesson enters a
   lower layer only through review. The brief shrinks to a pointer. The overlay mechanism
   (overlayfs or a composed copy) is left to environment provisioning.
3. **Its follow-ups:** SORTYARD-304 `sy-item-layer-prior-attempts` (prior attempts and how each
   stopped; today a build gets no history and a replacement item gets nothing from the one it
   replaces), SORTYARD-305 `sy-project-agent-layer` (repo conventions), SORTYARD-306
   (approved lessons within a context budget per job class). All Backlog.
4. **Per-harness environments** (SORTYARD-336, Backlog; meta-harness
   `projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`): each harness starts
   "with a brief and a layered workspace" and runs "in an environment per harness and job class,
   not one shared worker image". See the [harness runner](03-harness-runner.md#built-vs-designed).
5. **Release discipline:** SORTYARD-291 (a Job's spec and image from one kernel release) and
   SORTYARD-293 (a worker or chart change installs as a merge), both Backlog. Today a worker
   change needs the estate image rebuilt ([Operations](../operations.md#the-worker-image)).

## Standing alone

On its own this subsystem could offer **"prove this box has what this job needs, then give the
job a reproducible box and file view"**: a needs vocabulary (`secret:`, `service:`,
`repository:`, `tool:`, `credential:`, `data:`), probes with recorded results, gap items routed
to a resolver, and a pod template with a fixed security floor and a clean checkout.

It would need from outside: a way to run a short pod and read its termination message (the jobs
port); a git host with scoped tokens; a registry and cluster that pull by digest; a source of
stored credentials if probes should see them; a workflow that holds an item in a wait and
re-plans it when a gap closes.

It could expose: lane and need validation, the probe set, gap items, and (once designed parts
exist) environment and layer-stack definitions resolved and pinned per item. Today the pod
template and the brief are functions inside the harness runner's module
([`manifest`](../../../src/sortyard/lane/worker.py#L1095), [`brief`](../../../src/sortyard/lane/worker.py#L864)), so
the boundary exists in the design, not yet in the code.
