# Definitions registry

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [18. Definitions registry](../components/18-definitions-registry.md)
**State:** partial. Built for two kinds (state table, decision policy) with adoption, checks, history, follow-the-default and per-item pins; every other kind in the vision is designed only.

The definitions registry keeps the versioned documents Sortyard runs by, per workspace and per
project. Adopting a version checks it first, writes it as a new immutable row with its audit
entry and ledger event, and changes nothing for running items: each item pins, at admission,
the versions it will run under to its end. Terms: [Concepts: definitions and rules](../concepts.md#definitions-and-rules).

## Boundary

**Inside:**

- the store, resolution, checks and adoption: [`definitions.py`](../../../src/sortyard/definitions.py);
- the six served operations: [`api/definitions.py`](../../../src/sortyard/api/definitions.py);
- the `sortyard.workflow` table as a registry ([`0020_definitions.sql`](../../../charts/sortyard/migrations/0020_definitions.sql)) and the
  write-once pin ([`0021_item_definitions.sql`](../../../charts/sortyard/migrations/0021_item_definitions.sql));
- resolving and pinning at admission: [`pin_for`](../../../src/sortyard/api/handlers.py#L3666), [`keep_pin`](../../../src/sortyard/api/handlers.py#L3746);
- the console editor: [`console/src/settings/Workflows.tsx`](../../../console/src/settings/Workflows.tsx) (Settings › Workflows).

**Outside:**

- what a state table and a decision policy mean, and the loaders the registry calls:
  [Workflow management](05-workflow-management.md);
- the doctrine text: a chart value set by the estate install, not a definition
  ([Evidence and doctrine](10-evidence-and-doctrine.md), [Doctrine: how the text reaches the agents](../doctrine.md#how-the-text-reaches-the-agents));
- lane capability files (the only source of a dependency set) and environments:
  [Environment and workspace](13-environment-and-workspace.md);
- roles, project-confined tokens, audit and the append-only ledger: [Identity, policy and audit](09-identity-policy-audit.md);
- the ask route a person-owned state is checked against: [Task tracker](08-task-tracker.md) (`kernel/asks.py`);
- shipping a new image or chart (the image default changes only with a release): [Infrastructure integrations](14-infrastructure-integrations.md);
- job definitions and triggers: [Triggers and event intake](06-triggers-and-event-intake.md) (designed);
- views as definitions: [Console, concierge and views](15-console-concierge-views.md) (designed).

## Abstractions it provides

| Contract | What it promises | API and code |
|---|---|---|
| **Effective definition** | For a kind and a scope: the project's latest version, else the workspace's, else the image's file byte for byte. A latest version that says `follow = "default"` resolves to the image's file as it is now, naming that version as `followed_by`. | [`getEffectiveDefinition`](../../../spec/openapi.json#L22203) (admin, operator, viewer); [`resolve`](../../../src/sortyard/definitions.py#L486) |
| **Image default** | The image's state table; for the policy, the deployment's file (`SORTYARD_DECISION_POLICY`, chart `kernel.decisionPolicy`) when set, else the image's. Read-only: it changes only with a release or a chart value. | [`getDefaultDefinition`](../../../spec/openapi.json#L22284); [`image_text`](../../../src/sortyard/definitions.py#L391), [`default`](../../../src/sortyard/definitions.py#L405) |
| **History** | Every version adopted in a scope, newest first, each with adopter, time, reason and `follow`. | [`listDefinitionVersions`](../../../spec/openapi.json#L22354), [`getDefinitionVersion`](../../../spec/openapi.json#L22558); [`versions`](../../../src/sortyard/definitions.py#L468), [`version`](../../../src/sortyard/definitions.py#L474) |
| **Dry-run check** | Every broken rule of a text, without writing anything: `{ok, errors}`. | [`checkDefinition`](../../../spec/openapi.json#L22638) (admin, operator); [`check`](../../../src/sortyard/definitions.py#L363) |
| **Checked adoption** | A text that breaks a rule gets no row (422, code `definition` or `nobody-to-answer`, with `errors`). An identical repeat (same text or follow, adopter and reason as the latest) adopts once (200 instead of 201). The row, its audit entry and its ledger event are written in one transaction. | [`adoptDefinitionVersion`](../../../spec/openapi.json#L22427) (admin, operator); [`adopt`](../../../src/sortyard/definitions.py#L503), [`_adopt`](../../../src/sortyard/definitions.py#L611) |
| **Someone to ask** | A table and policy that, together, would leave a person-owned state with a question cause nobody on the ask route (operator, admin) can answer out of it are refused, checked against the other kind as resolved for each affected scope. | [`nobody_to_answer`](../../../src/sortyard/definitions.py#L126), [`_someone_to_ask`](../../../src/sortyard/definitions.py#L574) |
| **Pin per item** | At admission the effective versions of every kind are resolved, stored ones checked again by today's rules (refused 422 `admission` if stale), and written once to `item_pin` before the workflow starts; a retried admission reads the same pin back. | [`pin_for`](../../../src/sortyard/api/handlers.py#L3666), [`keep_pin`](../../../src/sortyard/api/handlers.py#L3746); read via [`getItemTimeline`](../../../spec/openapi.json#L17394) (`definitions`) |
| **Rollout floor** | The highest rules level a table may be adopted at is a deployment setting, so a new level is read by one release and adopted only once no release that cannot read it can be rolled back to. | [`adoptable`](../../../src/sortyard/definitions.py#L83), [`ADOPT_LEVEL_ENV`](../../../src/sortyard/definitions.py#L74); chart [`definitions.adoptLevel`](../../../charts/sortyard/values.yaml#L26), set in [`api.yaml:92`](../../../charts/sortyard/templates/api.yaml#L92) |

Scope rules ([`api/definitions.py`](../../../src/sortyard/api/definitions.py)): `project_id` is a query parameter on reads and a body
field on adoption; absent means the workspace's own. A project-confined token reads its own
project's, the workspace's and the image's, and adopts only for its own project
([`workspace_wide`](../../../src/sortyard/api/definitions.py#L141) refuses it the workspace scope). A text is at most 256 KiB
([`_TEXT_LIMIT`](../../../src/sortyard/api/definitions.py#L34)) and may not hold NUL.

## Abstractions it depends on

| Contract | Provided today by |
|---|---|
| A loader and checker for each kind's text (pure functions) | [Workflow management](05-workflow-management.md): [`states.errors`](../../../src/sortyard/kernel/states.py#L568), [`states.load`](../../../src/sortyard/kernel/states.py#L462), [`policy.errors`](../../../src/sortyard/kernel/policy.py#L186), [`policy.grants`](../../../src/sortyard/kernel/policy.py#L78) |
| The owner names workers register and the modes they work in | [Harness runner](03-harness-runner.md): the image table's owners, `CHECKER_OWNER`, [`lane.worker.MODES`](../../../src/sortyard/lane/worker.py#L151) |
| The ask route (who is asked, in order) | [Task tracker](08-task-tracker.md): [`asks.ROUTE`](../../../src/sortyard/kernel/asks.py#L42) |
| A transactional store with append-only rows and advisory locks | Postgres, through [Identity, policy and audit](09-identity-policy-audit.md)'s `store` helpers |
| Two-party audit entry and ledger event per write | [Identity, policy and audit](09-identity-policy-audit.md): [`store.record`](../../../src/sortyard/api/store.py#L454) |
| A caller identity with role and project scope | [Identity, policy and audit](09-identity-policy-audit.md) |
| Lane capability files for the dependency set | [Environment and workspace](13-environment-and-workspace.md): `kernel/capabilities.py`, the lanes ConfigMap |
| A release that carries the image defaults, and chart values for the deployment's policy and adopt level | [Infrastructure integrations](14-infrastructure-integrations.md) |

## Mechanics

### Data model

| Table | Migration | Contents |
|---|---|---|
| `sortyard.workflow` | created in [`0001_domain_and_ledger.sql:636`](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L636) (UPDATE refused); registry columns and checks in [`0020_definitions.sql:18`](../../../charts/sortyard/migrations/0020_definitions.sql#L18); DELETE and TRUNCATE refused at [`0020:30`](../../../charts/sortyard/migrations/0020_definitions.sql#L30); kind check widened to `dependency-set` in [`0023_dependency_sets.sql:11`](../../../charts/sortyard/migrations/0023_dependency_sets.sql#L11) | One row per adopted version. `doc` holds `id`, `version` (`"1"`, `"2"`, ...), `kind`, `name = "item"`, optional `project_id`, `text`, `record` (the checked record), optional `follow`, `adopted_by`, optional `reason`, `content_hash`. Ids are `<kind>/workspace/<workspace>` or `<kind>/project/<project>` ([`definition_id`](../../../src/sortyard/definitions.py#L422)); generated columns `kind`, `project_id`, `number` index it. |
| `sortyard.item_pin` | [`0021_item_definitions.sql:28`](../../../charts/sortyard/migrations/0021_item_definitions.sql#L28); immutable trigger at [line 40](../../../charts/sortyard/migrations/0021_item_definitions.sql#L40) | Per item, written once before its workflow starts: `definitions` (a ref per kind: kind, scope, project, version), `table_record` (the table the workflow starts on, a lane's check-limit applied), `merged_states`, `decision_policy` (the rules). |
| `sortyard.item_spec` columns | [`0021_item_definitions.sql:19`](../../../charts/sortyard/migrations/0021_item_definitions.sql#L19) | The same `definitions`, `merged_states` and `decision_policy`, written with the item's spec ([`admission.py:495`](../../../src/sortyard/kernel/admission.py#L495)). The kernel's decision step reads the policy from here ([`pinned_policy`](../../../src/sortyard/lane/runtime.py#L628)); `requestItemChange` reads the policy from here and the table from `item_pin` ([`_asked_row`](../../../src/sortyard/api/handlers.py#L3026)). |
| `sortyard.audit_log`, `sortyard.event` | [`0001_domain_and_ledger.sql:111`](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L111), [`:658`](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L658) | One audit entry (`create`) and one event (transition `adopt`, object kind `workflow`) per adoption ([`_adopt`](../../../src/sortyard/definitions.py#L654)). |

A version that follows the default stores, beside `follow`, a copy of the default's text and
record at adoption time ([`_stored`](../../../src/sortyard/definitions.py#L428)). This release ignores the copy and resolves to
the current default; a release before follow existed reads the copy and admits under it rather
than refusing an empty text.

### What adoption checks (state table)

[`_table_errors`](../../../src/sortyard/definitions.py#L235) reports every rule it finds broken, not only the first:

1. the loader's zero-stall rules ([`states.errors`](../../../src/sortyard/kernel/states.py#L568));
2. the rules level: one this release reads (`READ = (8, 9)`, [line 69](../../../src/sortyard/definitions.py#L69)) and the
   deployment adopts (`adoptable()`);
3. `review.blocking` names only kinds every worker image carries (`security`, `data-loss`; [line 272](../../../src/sortyard/definitions.py#L272));
4. `checking`, `reviewing` and `fixing` stay, with their image owners ([`GUARDED`](../../../src/sortyard/definitions.py#L67), [line 279](../../../src/sortyard/definitions.py#L279));
5. `checking`'s limit is a duration (a lane's check-limit replaces it; [line 294](../../../src/sortyard/definitions.py#L294));
6. every owner is one a worker registers, a decision state is owned by `decision-service`, and an
   executor or reviewer owns only states named for its mode ([line 305](../../../src/sortyard/definitions.py#L305));
7. exactly one terminal state named `merged` carries `lifecycle = "merged"` (a release before
   pinning clears links only on it; [line 332](../../../src/sortyard/definitions.py#L332));
8. each review state handles both `approved` and `findings` ([line 354](../../../src/sortyard/definitions.py#L354)).

A decision policy is checked by [`policy.errors`](../../../src/sortyard/kernel/policy.py#L186): `{version = 1, rules = [...]}`,
only known keys, non-empty string values, every rule with `answer` and `reverse`. Then, for both
kinds, the paired check: under one advisory lock per workspace
([line 567](../../../src/sortyard/definitions.py#L567)), the new text is tried with the other kind as each affected scope
resolves it (a workspace adoption also with each project that inherits the kind), and refused
with `nobody-to-answer` if a person-owned state is left with no answer the ask route may give
that leads out of it. Closing answers, `@origin` and `@asked` never count.

### Adoption sequence

```mermaid
sequenceDiagram
    participant C as Console or CLI
    participant API as api/definitions.py
    participant R as definitions.py
    participant DB as Postgres
    C->>API: POST definitions/state-table/check text
    API->>R: check kind text
    R-->>API: errors
    API-->>C: 200 ok and errors
    C->>API: POST definitions/state-table/versions text project_id reason
    API->>API: scope, project exists, workspace_wide if no project
    API->>R: adopt
    R->>R: check, refuse with errors if any
    R->>DB: lock definitions-paired workspace
    R->>DB: resolve paired kind per scope, nobody_to_answer
    R->>DB: lock definition id, read latest
    alt same text, follow, adopter and reason
        R-->>API: latest, not made
        API-->>C: 200
    else new version
        R->>DB: INSERT workflow row with content_hash
        R->>DB: audit create and event adopt
        R-->>API: version, made
        API-->>C: 201
    end
```

### Pinning at admission

```mermaid
flowchart TD
    A[admitItem or admitBacklogEntry] --> B{pin row for this id}
    B -- yes --> C[use pinned table and refs]
    B -- no, item admitted before pins --> D[table it started on]
    B -- no --> E[resolve each kind: project, workspace, default]
    E --> F{stored version passes today's checks}
    F -- no --> G[422 admission with reasons]
    F -- yes --> H[apply lane check-limit or history limit]
    H --> I[keep_pin: write item_pin, own connection, committed]
    I --> J[start item workflow with table record]
```

The pin is committed on its own connection before the workflow starts
([`keep_pin`](../../../src/sortyard/api/handlers.py#L3746)), so a retried admission whose first answer was lost pins the
same versions the started workflow runs on. A dependency set is always pinned as the default
(the lane file, an empty record) and never read from the table
([`_rows`](../../../src/sortyard/definitions.py#L460)).

## Intended use

- **Workspace admins and operators** tune how items move for a workspace or one project: check a
  text, adopt it, read the history, or go back to following the image default. The console's
  Settings › Workflows page does exactly these calls and checks before it saves
  ([`Workflows.tsx:140`](../../../console/src/settings/Workflows.tsx#L140)).
- **Viewers** read the effective version and its history.
- **The kernel** never reads the registry while an item runs: it reads only the item's pin.
- **Deployers** set the policy default (`kernel.decisionPolicy`) and the adopt level
  (`definitions.adoptLevel`) in the chart.

## Doctrine it carries

The registry carries no R1–R10 rule directly. It carries two guarantees the doctrine page lists
outside the rules ([What is not a doctrine rule](../doctrine.md#what-is-not-a-doctrine-rule)): audit that cannot be turned
off (each adoption is one audit entry and event, both append-only) and immutable history
(`workflow` and `item_pin` refuse UPDATE, DELETE and TRUNCATE). Indirectly it protects
[R9](../doctrine.md#r9-no-finding-is-dropped): the guarded states and the "someone to ask" check keep a
table from removing the review or leaving a stop nobody can answer.

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| Unknown kind (including `dependency-set` on reads) | 404 definition kind ([`_kind`](../../../src/sortyard/api/definitions.py#L38)) | none | none |
| Adopting a dependency set | 422, code `definition`, `errors: [LANE_FILE_ONLY]` ([line 118](../../../src/sortyard/api/definitions.py#L118)) | none | none |
| Text breaks a rule | 422, code `definition`, `errors` lists every rule found | Settings › Workflows shows the errors from `checkDefinition` and does not send the adoption | none |
| Person-owned state left with no one to answer | 422, code `nobody-to-answer` | Shown as an error | none |
| Rules level read but not adopted under `SORTYARD_ADOPT_LEVEL` | 422, error names the setting and the level | Shown as an error | none |
| Both or neither of `text` and `follow`; `project_id: null` | 422 | none | none |
| Project-confined token adopts for the workspace | 403, code `project_scope` ([`workspace_wide`](../../../src/sortyard/api/handlers.py#L215)) | none | none |
| A stored version no longer passes today's checks | `admitItem` answers 422, code `admission`, `reasons` naming kind, scope and version ([handlers.py:3696](../../../src/sortyard/api/handlers.py#L3696)) | none | none |
| Direct UPDATE or DELETE of a version or pin | Database refuses (`sortyard.refuse`) | none | none |

## Built vs designed

**Built:** kinds `state-table` and `decision-policy`; resolve, history, check, adopt,
follow-default; paired someone-to-ask check; per-item pins; the adopt-level rollout setting; the
console editor. Earlier board items for definitions are SORTYARD-12 **Done** (definitions loader
and seed corpus, Phase 1) and the cancelled SORTYARD-26, SORTYARD-105.

**Partly built:** `dependency-set` is a kind in the store's check and in every pin, but adoption
is refused and the lane file is always the set (audit of 2026-12-07, S2).

**Designed only:**

- job definitions (workflow DAG, job class, input schema, limits) started by triggers:
  SORTYARD-334 **Backlog**; meta-harness `projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`;
- environments per job class as definitions: SORTYARD-294 **Backlog**;
- layers: SORTYARD-303 **Backlog**;
- views as versioned definitions: SORTYARD-338 **Backlog**;
- evals and tuning candidates adopted only as definition versions: SORTYARD-331, SORTYARD-332 **Backlog**;
- connector and ask schemas in the registry: SORTYARD-335, SORTYARD-340 **Backlog**;
- doctrine as a versioned definition (today a chart value);
- rollout and rollback beyond adopting a new version or following the default;
- the system shipping changes to itself as a merge: SORTYARD-293 **Backlog**, SORTYARD-291 **Backlog**.

**Other definition stores.** Migration 0001 also has immutable §3 definition tables (`agent`,
`archetype`, `policy`, `prioritization_policy`, `sequencing_policy`, ...). Of these only `policy`
is written through served operations (`createPolicy`, `proposePolicyVersion`, with
reads of policies, prioritization and sequencing policies served too); no kernel, lane or
service code reads them (checked by grep at `10397b99`). They are not the decision policy.

**Not verified:** whether any deployment has adopted a non-default version.

## Standing alone

The registry is a small, general versioned-document store with a pluggable checker per kind. On
its own it could offer: scoped resolution (project, workspace, shipped default), immutable
versions with audit, dry-run checks, idempotent adoption, follow-the-default, a rollout floor
for format levels, and write-once pins per consumer.

It would need from outside: a checker per kind (today the workflow loaders), a principal with
roles and project scope, an audit and event writer, and a source for the shipped defaults. Its
coupling to Sortyard today is in `_table_errors` (guarded state names, worker owners and modes,
the `merged` state) and in `nobody_to_answer` (the ask route); a new kind would bring its own
checker, as the roadmap's job definitions, environments and views would.
