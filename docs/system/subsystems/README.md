# Subsystems: deep dives

**Checked against:** sortyard `10397b99` (main, 2026-12-11).

The [component pages](../components/README.md) describe the platform breadth-first: eighteen
parts, a page each, short. These pages go deep on **subsystems**: the boundaries you would draw
if you had to run, replace or ship one part of Sortyard on its own. A subsystem may cover one
component, several, or only part of one; each page names the components it covers. Words are
as in [Concepts](../concepts.md).

Every page has the same sections:

| Section | What it answers |
|---|---|
| Boundary | What is inside, what is outside, and which subsystem owns each outside thing |
| Abstractions it provides | The contracts it offers, with the served API operations and code lines |
| Abstractions it depends on | What it needs, named as contracts, and who provides each today |
| Mechanics | Tables and migrations, the state machine, the main path as a sequence |
| Intended use | Who uses it and for what |
| Doctrine it carries | Which of [R1–R10](../doctrine.md) it holds, and why |
| Failure modes and how they show | Each failure in the API, the console and on the board |
| Built vs designed | What runs, what is only designed, with SORTYARD board numbers |
| Standing alone | What it could offer by itself given its dependencies (a boundary, not a verdict) |

Only 94 of the 245 operations in [`spec/openapi.json`](../../../spec/openapi.json) are served
(the set is `_OPERATIONS` in [`api/permissions.py`](../../../src/sortyard/api/permissions.py#L55)).
Every operation these pages cite was checked against that set; the others are marked
**(design, not served)**. Claims the authors could not confirm are marked **Not verified**.

## The subsystems

| # | Subsystem | Components | State at `10397b99` |
|---|---|---|---|
| 01 | [Model-provider gateway](01-model-provider-gateway.md) | [10](../components/10-harness-provider-interface.md) (part) | **Mostly designed**: per-stage provider choice built; gateway endpoints (AI Studio, OpenRouter, Bedrock, Vertex) not (SORTYARD-337) |
| 02 | [Credential manager](02-credential-manager.md) | [10](../components/10-harness-provider-interface.md) | **Partial**: slots, fenced writes, sign-in, precedence, per-Job copies, use evidence |
| 03 | [Harness runner](03-harness-runner.md) | [1](../components/01-job-runner.md), [3](../components/03-runtime-harness.md) | **Built** for one harness shape; adapter contract designed (SORTYARD-336) |
| 04 | [Job orchestrator](04-job-orchestrator.md) | [2](../components/02-orchestration.md) | **Partial**: one Temporal workflow per item, slots, observer; no job definitions, drain or steering |
| 05 | [Workflow management](05-workflow-management.md) | [5](../components/05-workflow-system.md) | **Partial**: one workflow ("change", table v9) |
| 06 | [Triggers and event intake](06-triggers-and-event-intake.md) | [17](../components/17-connectors-and-events.md), [18](../components/18-definitions-registry.md) (parts) | **Mostly designed**: work starts only through admission (SORTYARD-334) |
| 07 | [Notifications and connectors](07-notifications-and-connectors.md) | [17](../components/17-connectors-and-events.md) | **Partial**: GitHub and CI by polling; notifications and registry designed (SORTYARD-320–329, 335) |
| 08 | [Task tracker](08-task-tracker.md) | [9](../components/09-api-control-plane.md), [12](../components/12-planner.md) (parts) | **Built**: backlog, items, queue, asks, answers; asks inbox designed (SORTYARD-340) |
| 09 | [Identity, policy and audit](09-identity-policy-audit.md) | [13](../components/13-policy-and-identity.md), [9](../components/09-api-control-plane.md) (audit) | **Partial**: principals, two-party audit, break-glass; audit not readable by API |
| 10 | [Evidence and doctrine](10-evidence-and-doctrine.md) | cross-cutting | **Partial**: most rules held in code; R5 and R10 targets open |
| 11 | [Budget and capacity](11-budget-and-capacity.md) | [15](../components/15-budget-and-capacity.md) | **Capacity only**: failover and wait; usage and budgets designed (SORTYARD-308–313) |
| 12 | [Definitions registry](12-definitions-registry.md) | [18](../components/18-definitions-registry.md) | **Partial**: two kinds (state table, decision policy) with pins |
| 13 | [Environment and workspace](13-environment-and-workspace.md) | [14](../components/14-environment-provisioning.md), [6](../components/06-layered-persistence.md) | **Partial**: one image per lane, need probes, checkout plus brief; layers designed |
| 14 | [Infrastructure integrations](14-infrastructure-integrations.md) | [4](../components/04-synthetics.md) (part), [1](../components/01-job-runner.md) (k8s side), chart | **Partial**: Jobs, RBAC, chart, OTLP traces, kept logs; no metrics (SORTYARD-330) |
| 15 | [Console, concierge and views](15-console-concierge-views.md) | [11](../components/11-user-interface.md) | **Partial**: console and built-in views; user views and concierge designed (SORTYARD-338, 339) |

Components [7 (memory)](../components/07-memory-systems.md), [8 (RPC)](../components/08-rpc.md),
[12 (planner)](../components/12-planner.md) and [16 (evals)](../components/16-evals-and-tuning.md)
have no subsystem page of their own: they are mostly unbuilt, and the parts that exist sit
inside the task tracker (admission, backlog), the orchestrator (answers at stops) and the
infrastructure page (run data).

## Dependency graph

An arrow points from a subsystem to the subsystem it **depends on**; the label is the contract.
The arrows were taken from each page's "Abstractions it depends on" section. The first graph is
what runs at `10397b99`; the second adds only the designed edges (dashed).

### Built

```mermaid
flowchart TD
    subgraph front["People and events in"]
        S15["15 Console, concierge and views"]
        S06["06 Triggers and event intake"]
        S07["07 Notifications and connectors"]
    end
    subgraph work["Work and its rules"]
        S08["08 Task tracker"]
        S05["05 Workflow management"]
        S04["04 Job orchestrator"]
        S12["12 Definitions registry"]
    end
    subgraph exec["Running a job"]
        S03["03 Harness runner"]
        S13["13 Environment and workspace"]
        S01["01 Model-provider gateway"]
        S02["02 Credential manager"]
        S11["11 Budget and capacity"]
    end
    subgraph base["Foundations"]
        S09["09 Identity, policy and audit"]
        S10["10 Evidence and doctrine"]
        S14["14 Infrastructure integrations"]
    end
    S01 -->|"credential resolution"| S02
    S01 -->|"job env assembly"| S03
    S01 -->|"admin role, audit"| S09
    S02 -->|"stage provider choice"| S01
    S02 -->|"job launch, witness record"| S03
    S02 -->|"transition recording"| S04
    S02 -->|"roles, audit"| S09
    S02 -->|"capacity marks"| S11
    S02 -->|"Secrets, RBAC, Postgres"| S14
    S02 -->|"doctrine rules, seal"| S10
    S03 -->|"durable stays, outcome signals"| S04
    S03 -->|"one resolved credential"| S02
    S03 -->|"item spec and inputs"| S08
    S03 -->|"repo-scoped git tokens"| S07
    S03 -->|"Kubernetes Jobs API"| S14
    S03 -->|"worker image, sandbox"| S13
    S03 -->|"push and use audit"| S09
    S03 -->|"redaction, sealing"| S10
    S03 -->|"capacity marks"| S11
    S03 -->|"outcome vocabulary"| S05
    S04 -->|"state table, decisions"| S05
    S04 -->|"pinned table versions"| S12
    S04 -->|"build, fix, review owners"| S03
    S04 -->|"planning and need owners"| S13
    S04 -->|"CI and merge owners"| S07
    S04 -->|"admission, requests"| S08
    S04 -->|"ledger, audit"| S09
    S04 -->|"Temporal server, Postgres"| S14
    S05 -->|"durable workflow engine"| S04
    S05 -->|"pinned table and policy"| S12
    S05 -->|"owner work"| S03
    S05 -->|"transition recording, asks"| S08
    S05 -->|"roles, audit"| S09
    S05 -->|"unforgeable results"| S10
    S05 -->|"slots, capacity waits"| S11
    S06 -->|"start workflow, signals"| S04
    S06 -->|"admission gate"| S08
    S06 -->|"acting identity"| S09
    S06 -->|"observer deployment"| S14
    S07 -->|"App key Secret mount"| S14
    S07 -->|"check caches, ledger"| S08
    S07 -->|"polling loop"| S06
    S08 -->|"durable item workflow"| S04
    S08 -->|"state table, policy"| S05
    S08 -->|"caller identity, audit"| S09
    S08 -->|"pinned definitions"| S12
    S08 -->|"need probes"| S13
    S08 -->|"lane files mounted"| S14
    S08 -->|"redacted findings"| S10
    S09 -->|"run's bound principal"| S04
    S09 -->|"run credential binding"| S02
    S09 -->|"migrations, OIDC secret"| S14
    S09 -->|"answers by cause"| S05
    S10 -->|"Job shape, collection"| S03
    S10 -->|"credential seal, start key"| S02
    S10 -->|"append-only two-party audit"| S09
    S10 -->|"stop and ask a person"| S05
    S10 -->|"findings reads"| S08
    S10 -->|"pod isolation"| S14
    S11 -->|"credential pool"| S02
    S11 -->|"capacity outcome"| S03
    S11 -->|"durable waits"| S04
    S11 -->|"capacity to waiting"| S05
    S11 -->|"asks list"| S08
    S11 -->|"per-job stats, traces"| S14
    S12 -->|"table, policy loaders"| S05
    S12 -->|"owners and modes"| S03
    S12 -->|"ask route roles"| S08
    S12 -->|"roles, scope, audit"| S09
    S12 -->|"lane capability files"| S13
    S12 -->|"chart defaults"| S14
    S13 -->|"Job launch, status"| S03
    S13 -->|"planning, waiting stays"| S04
    S13 -->|"stored credentials"| S02
    S13 -->|"repo-scoped git tokens"| S07
    S13 -->|"definitions, pins"| S12
    S13 -->|"image registry, cluster"| S14
    S13 -->|"item spec"| S08
    S13 -->|"R10 floor"| S10
    S14 -->|"stays and Job ends"| S04
    S14 -->|"container results"| S03
    S14 -->|"one redaction function"| S10
    S14 -->|"credential per Job"| S02
    S15 -->|"sessions, roles, CSRF"| S09
    S15 -->|"items, backlog, asks"| S08
    S15 -->|"runs, throughput"| S04
    S15 -->|"redacted findings"| S10
    S15 -->|"provider config"| S01
    S15 -->|"credential writes, sign-in"| S02
    S15 -->|"bundle in image"| S14
```

### Designed only

```mermaid
flowchart TD
    subgraph front["People and events in"]
        S15["15 Console, concierge and views"]
        S06["06 Triggers and event intake"]
        S07["07 Notifications and connectors"]
    end
    subgraph work["Work and its rules"]
        S08["08 Task tracker"]
        S05["05 Workflow management"]
        S04["04 Job orchestrator"]
        S12["12 Definitions registry"]
    end
    subgraph exec["Running a job"]
        S03["03 Harness runner"]
        S13["13 Environment and workspace"]
        S01["01 Model-provider gateway"]
        S02["02 Credential manager"]
        S11["11 Budget and capacity"]
    end
    subgraph base["Foundations"]
        S09["09 Identity, policy and audit"]
        S10["10 Evidence and doctrine"]
        S14["14 Infrastructure integrations"]
    end
    S01 -.->|"harness adapter"| S03
    S01 -.->|"usage sink"| S11
    S04 -.->|"budget gate"| S11
    S06 -.->|"events in"| S07
    S06 -.->|"job definitions"| S12
    S06 -.->|"per-trigger budget"| S11
    S07 -.->|"connector credential resolution"| S02
    S07 -.->|"asks, item changes"| S08
    S07 -.->|"channel identities"| S09
    S08 -.->|"ask delivery"| S07
    S11 -.->|"gateway usage"| S01
    S15 -.->|"definitions, views"| S12
    S15 -.->|"channels"| S07
    S15 -.->|"usage"| S11
```

### What the graph shows

- **Foundations everything leans on.** [Identity, policy and audit](09-identity-policy-audit.md)
  (who is calling, two-party audit), [Evidence and doctrine](10-evidence-and-doctrine.md)
  (redaction, sealing, the rules) and [Infrastructure integrations](14-infrastructure-integrations.md)
  (Kubernetes, Postgres, Temporal, traces, logs) depend on few others and are depended on by
  most.
- **The work loop.** [Task tracker](08-task-tracker.md) → [Job orchestrator](04-job-orchestrator.md)
  → [Workflow management](05-workflow-management.md) → [Harness runner](03-harness-runner.md) is
  the path every item takes; the [Definitions registry](12-definitions-registry.md) pins what it
  runs by.
- **Credentials in the middle.** The [Credential manager](02-credential-manager.md) sits between
  the runner (one resolved credential per Job, sealed use evidence) and
  [Budget and capacity](11-budget-and-capacity.md) (capacity marks per credential). The
  designed [Model-provider gateway](01-model-provider-gateway.md) is the API-key path beside it;
  subscriptions never go through it.
- **The designed edges cluster at the edges of the system**: triggers, connectors, the
  concierge, user views, budgets and gateways. Most of them land on contracts that already exist
  (admission, the item workflow's signals, credential resolution, the definitions registry).

## Every edge

| From | Depends on | Contract |
|---|---|---|
| [01 Model-provider gateway](01-model-provider-gateway.md) | [02 Credential manager](02-credential-manager.md) | credential resolution |
| [01 Model-provider gateway](01-model-provider-gateway.md) | [03 Harness runner](03-harness-runner.md) | job env assembly |
| [01 Model-provider gateway](01-model-provider-gateway.md) | [03 Harness runner](03-harness-runner.md) | harness adapter (designed) |
| [01 Model-provider gateway](01-model-provider-gateway.md) | [11 Budget and capacity](11-budget-and-capacity.md) | usage sink (designed) |
| [01 Model-provider gateway](01-model-provider-gateway.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | admin role, audit |
| [02 Credential manager](02-credential-manager.md) | [01 Model-provider gateway](01-model-provider-gateway.md) | stage provider choice |
| [02 Credential manager](02-credential-manager.md) | [03 Harness runner](03-harness-runner.md) | job launch, witness record |
| [02 Credential manager](02-credential-manager.md) | [04 Job orchestrator](04-job-orchestrator.md) | transition recording |
| [02 Credential manager](02-credential-manager.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | roles, audit |
| [02 Credential manager](02-credential-manager.md) | [11 Budget and capacity](11-budget-and-capacity.md) | capacity marks |
| [02 Credential manager](02-credential-manager.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | Secrets, RBAC, Postgres |
| [02 Credential manager](02-credential-manager.md) | [10 Evidence and doctrine](10-evidence-and-doctrine.md) | doctrine rules, seal |
| [03 Harness runner](03-harness-runner.md) | [04 Job orchestrator](04-job-orchestrator.md) | durable stays, outcome signals |
| [03 Harness runner](03-harness-runner.md) | [02 Credential manager](02-credential-manager.md) | one resolved credential |
| [03 Harness runner](03-harness-runner.md) | [08 Task tracker](08-task-tracker.md) | item spec and inputs |
| [03 Harness runner](03-harness-runner.md) | [07 Notifications and connectors](07-notifications-and-connectors.md) | repo-scoped git tokens |
| [03 Harness runner](03-harness-runner.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | Kubernetes Jobs API |
| [03 Harness runner](03-harness-runner.md) | [13 Environment and workspace](13-environment-and-workspace.md) | worker image, sandbox |
| [03 Harness runner](03-harness-runner.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | push and use audit |
| [03 Harness runner](03-harness-runner.md) | [10 Evidence and doctrine](10-evidence-and-doctrine.md) | redaction, sealing |
| [03 Harness runner](03-harness-runner.md) | [11 Budget and capacity](11-budget-and-capacity.md) | capacity marks |
| [03 Harness runner](03-harness-runner.md) | [05 Workflow management](05-workflow-management.md) | outcome vocabulary |
| [04 Job orchestrator](04-job-orchestrator.md) | [05 Workflow management](05-workflow-management.md) | state table, decisions |
| [04 Job orchestrator](04-job-orchestrator.md) | [12 Definitions registry](12-definitions-registry.md) | pinned table versions |
| [04 Job orchestrator](04-job-orchestrator.md) | [03 Harness runner](03-harness-runner.md) | build, fix, review owners |
| [04 Job orchestrator](04-job-orchestrator.md) | [13 Environment and workspace](13-environment-and-workspace.md) | planning and need owners |
| [04 Job orchestrator](04-job-orchestrator.md) | [07 Notifications and connectors](07-notifications-and-connectors.md) | CI and merge owners |
| [04 Job orchestrator](04-job-orchestrator.md) | [08 Task tracker](08-task-tracker.md) | admission, requests |
| [04 Job orchestrator](04-job-orchestrator.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | ledger, audit |
| [04 Job orchestrator](04-job-orchestrator.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | Temporal server, Postgres |
| [04 Job orchestrator](04-job-orchestrator.md) | [11 Budget and capacity](11-budget-and-capacity.md) | budget gate (designed) |
| [05 Workflow management](05-workflow-management.md) | [04 Job orchestrator](04-job-orchestrator.md) | durable workflow engine |
| [05 Workflow management](05-workflow-management.md) | [12 Definitions registry](12-definitions-registry.md) | pinned table and policy |
| [05 Workflow management](05-workflow-management.md) | [03 Harness runner](03-harness-runner.md) | owner work |
| [05 Workflow management](05-workflow-management.md) | [08 Task tracker](08-task-tracker.md) | transition recording, asks |
| [05 Workflow management](05-workflow-management.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | roles, audit |
| [05 Workflow management](05-workflow-management.md) | [10 Evidence and doctrine](10-evidence-and-doctrine.md) | unforgeable results |
| [05 Workflow management](05-workflow-management.md) | [11 Budget and capacity](11-budget-and-capacity.md) | slots, capacity waits |
| [06 Triggers and event intake](06-triggers-and-event-intake.md) | [04 Job orchestrator](04-job-orchestrator.md) | start workflow, signals |
| [06 Triggers and event intake](06-triggers-and-event-intake.md) | [08 Task tracker](08-task-tracker.md) | admission gate |
| [06 Triggers and event intake](06-triggers-and-event-intake.md) | [07 Notifications and connectors](07-notifications-and-connectors.md) | events in (designed) |
| [06 Triggers and event intake](06-triggers-and-event-intake.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | acting identity |
| [06 Triggers and event intake](06-triggers-and-event-intake.md) | [12 Definitions registry](12-definitions-registry.md) | job definitions (designed) |
| [06 Triggers and event intake](06-triggers-and-event-intake.md) | [11 Budget and capacity](11-budget-and-capacity.md) | per-trigger budget (designed) |
| [06 Triggers and event intake](06-triggers-and-event-intake.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | observer deployment |
| [07 Notifications and connectors](07-notifications-and-connectors.md) | [02 Credential manager](02-credential-manager.md) | connector credential resolution (designed) |
| [07 Notifications and connectors](07-notifications-and-connectors.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | App key Secret mount |
| [07 Notifications and connectors](07-notifications-and-connectors.md) | [08 Task tracker](08-task-tracker.md) | check caches, ledger |
| [07 Notifications and connectors](07-notifications-and-connectors.md) | [08 Task tracker](08-task-tracker.md) | asks, item changes (designed) |
| [07 Notifications and connectors](07-notifications-and-connectors.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | channel identities (designed) |
| [07 Notifications and connectors](07-notifications-and-connectors.md) | [06 Triggers and event intake](06-triggers-and-event-intake.md) | polling loop |
| [08 Task tracker](08-task-tracker.md) | [04 Job orchestrator](04-job-orchestrator.md) | durable item workflow |
| [08 Task tracker](08-task-tracker.md) | [05 Workflow management](05-workflow-management.md) | state table, policy |
| [08 Task tracker](08-task-tracker.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | caller identity, audit |
| [08 Task tracker](08-task-tracker.md) | [12 Definitions registry](12-definitions-registry.md) | pinned definitions |
| [08 Task tracker](08-task-tracker.md) | [13 Environment and workspace](13-environment-and-workspace.md) | need probes |
| [08 Task tracker](08-task-tracker.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | lane files mounted |
| [08 Task tracker](08-task-tracker.md) | [10 Evidence and doctrine](10-evidence-and-doctrine.md) | redacted findings |
| [08 Task tracker](08-task-tracker.md) | [07 Notifications and connectors](07-notifications-and-connectors.md) | ask delivery (designed) |
| [09 Identity, policy and audit](09-identity-policy-audit.md) | [04 Job orchestrator](04-job-orchestrator.md) | run's bound principal |
| [09 Identity, policy and audit](09-identity-policy-audit.md) | [02 Credential manager](02-credential-manager.md) | run credential binding |
| [09 Identity, policy and audit](09-identity-policy-audit.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | migrations, OIDC secret |
| [09 Identity, policy and audit](09-identity-policy-audit.md) | [05 Workflow management](05-workflow-management.md) | answers by cause |
| [10 Evidence and doctrine](10-evidence-and-doctrine.md) | [03 Harness runner](03-harness-runner.md) | Job shape, collection |
| [10 Evidence and doctrine](10-evidence-and-doctrine.md) | [02 Credential manager](02-credential-manager.md) | credential seal, start key |
| [10 Evidence and doctrine](10-evidence-and-doctrine.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | append-only two-party audit |
| [10 Evidence and doctrine](10-evidence-and-doctrine.md) | [05 Workflow management](05-workflow-management.md) | stop and ask a person |
| [10 Evidence and doctrine](10-evidence-and-doctrine.md) | [08 Task tracker](08-task-tracker.md) | findings reads |
| [10 Evidence and doctrine](10-evidence-and-doctrine.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | pod isolation |
| [11 Budget and capacity](11-budget-and-capacity.md) | [02 Credential manager](02-credential-manager.md) | credential pool |
| [11 Budget and capacity](11-budget-and-capacity.md) | [03 Harness runner](03-harness-runner.md) | capacity outcome |
| [11 Budget and capacity](11-budget-and-capacity.md) | [04 Job orchestrator](04-job-orchestrator.md) | durable waits |
| [11 Budget and capacity](11-budget-and-capacity.md) | [05 Workflow management](05-workflow-management.md) | capacity to waiting |
| [11 Budget and capacity](11-budget-and-capacity.md) | [08 Task tracker](08-task-tracker.md) | asks list |
| [11 Budget and capacity](11-budget-and-capacity.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | per-job stats, traces |
| [11 Budget and capacity](11-budget-and-capacity.md) | [01 Model-provider gateway](01-model-provider-gateway.md) | gateway usage (designed) |
| [12 Definitions registry](12-definitions-registry.md) | [05 Workflow management](05-workflow-management.md) | table, policy loaders |
| [12 Definitions registry](12-definitions-registry.md) | [03 Harness runner](03-harness-runner.md) | owners and modes |
| [12 Definitions registry](12-definitions-registry.md) | [08 Task tracker](08-task-tracker.md) | ask route roles |
| [12 Definitions registry](12-definitions-registry.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | roles, scope, audit |
| [12 Definitions registry](12-definitions-registry.md) | [13 Environment and workspace](13-environment-and-workspace.md) | lane capability files |
| [12 Definitions registry](12-definitions-registry.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | chart defaults |
| [13 Environment and workspace](13-environment-and-workspace.md) | [03 Harness runner](03-harness-runner.md) | Job launch, status |
| [13 Environment and workspace](13-environment-and-workspace.md) | [04 Job orchestrator](04-job-orchestrator.md) | planning, waiting stays |
| [13 Environment and workspace](13-environment-and-workspace.md) | [02 Credential manager](02-credential-manager.md) | stored credentials |
| [13 Environment and workspace](13-environment-and-workspace.md) | [07 Notifications and connectors](07-notifications-and-connectors.md) | repo-scoped git tokens |
| [13 Environment and workspace](13-environment-and-workspace.md) | [12 Definitions registry](12-definitions-registry.md) | definitions, pins |
| [13 Environment and workspace](13-environment-and-workspace.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | image registry, cluster |
| [13 Environment and workspace](13-environment-and-workspace.md) | [08 Task tracker](08-task-tracker.md) | item spec |
| [13 Environment and workspace](13-environment-and-workspace.md) | [10 Evidence and doctrine](10-evidence-and-doctrine.md) | R10 floor |
| [14 Infrastructure integrations](14-infrastructure-integrations.md) | [04 Job orchestrator](04-job-orchestrator.md) | stays and Job ends |
| [14 Infrastructure integrations](14-infrastructure-integrations.md) | [03 Harness runner](03-harness-runner.md) | container results |
| [14 Infrastructure integrations](14-infrastructure-integrations.md) | [10 Evidence and doctrine](10-evidence-and-doctrine.md) | one redaction function |
| [14 Infrastructure integrations](14-infrastructure-integrations.md) | [02 Credential manager](02-credential-manager.md) | credential per Job |
| [15 Console, concierge and views](15-console-concierge-views.md) | [09 Identity, policy and audit](09-identity-policy-audit.md) | sessions, roles, CSRF |
| [15 Console, concierge and views](15-console-concierge-views.md) | [08 Task tracker](08-task-tracker.md) | items, backlog, asks |
| [15 Console, concierge and views](15-console-concierge-views.md) | [04 Job orchestrator](04-job-orchestrator.md) | runs, throughput |
| [15 Console, concierge and views](15-console-concierge-views.md) | [10 Evidence and doctrine](10-evidence-and-doctrine.md) | redacted findings |
| [15 Console, concierge and views](15-console-concierge-views.md) | [01 Model-provider gateway](01-model-provider-gateway.md) | provider config |
| [15 Console, concierge and views](15-console-concierge-views.md) | [02 Credential manager](02-credential-manager.md) | credential writes, sign-in |
| [15 Console, concierge and views](15-console-concierge-views.md) | [12 Definitions registry](12-definitions-registry.md) | definitions, views (designed) |
| [15 Console, concierge and views](15-console-concierge-views.md) | [07 Notifications and connectors](07-notifications-and-connectors.md) | channels (designed) |
| [15 Console, concierge and views](15-console-concierge-views.md) | [11 Budget and capacity](11-budget-and-capacity.md) | usage (designed) |
| [15 Console, concierge and views](15-console-concierge-views.md) | [14 Infrastructure integrations](14-infrastructure-integrations.md) | bundle in image |

## Differences from other pages found while writing these

Writing the deep dives turned up places where the code at `10397b99` and an existing page or
comment disagree. They are recorded here for whoever next edits those pages; the subsystem pages
describe the code.

- [Concepts](../concepts.md), *Dispatch*: a stay has one dispatch number
  ([`kernel/item.py`](../../../src/sortyard/kernel/item.py#L705)); a retry is a new stay with a
  new dispatch, and only a resumed stay keeps its dispatch. See [04](04-job-orchestrator.md).
- [Concepts](../concepts.md), *Lane*: lanes are files for the kernel, but the older lane
  document API (`listLanes` … `deleteLane`) is still served. See [08](08-task-tracker.md).
- [Doctrine](../doctrine.md), R3: the per-Job immutable credential copy is what holds R3 today;
  no current code sets a credential seal. See [02](02-credential-manager.md).
- [Doctrine](../doctrine.md), R5: a `capacity` result pushes nothing, so that Job's commits are
  not kept. See [02](02-credential-manager.md) and [11](11-budget-and-capacity.md).
- [Component 10](../components/10-harness-provider-interface.md): says the run binding is
  resolved but not enforced; the kernel passes the resolved run to the launcher, which makes no
  Job it cannot give that run's credential. See [02](02-credential-manager.md).
- [Component 1](../components/01-job-runner.md): `activeDeadlineSeconds` is what is left of the
  stay's limit when the owner is called, not the whole limit. See [03](03-harness-runner.md).
- [Component 4](../components/04-synthetics.md) and [Operations](../operations.md): the red-main
  interval defaults to 60 s in code and chart, not 30 s (**Not verified** whether the estate
  overrides it). Only the kernel exports traces. See [14](14-infrastructure-integrations.md).
- [Component 9](../components/09-api-control-plane.md): starting and revoking a browser session
  writes no audit entry. See [09](09-identity-policy-audit.md).
- [Component 11](../components/11-user-interface.md): admission reads operation ids and model
  schemas, not the console component catalog. See [15](15-console-concierge-views.md).
- Owner decision SY-DEC-040 says recurrence stays outside the product; the 2026-12-11 roadmap
  puts schedule triggers inside it. Open for SORTYARD-334; see [06](06-triggers-and-event-intake.md).
- Board: SORTYARD-285 is In Progress while its code is merged (install held). See
  [10](10-evidence-and-doctrine.md).
