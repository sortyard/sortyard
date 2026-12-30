# Sortyard domain model — frozen JSON Schemas (Phase 0)

These schemas freeze the domain model of the Sortyard design draft, §3 ("Domain model — the
logical objects"), as the contract for the API work that follows (Phase 0 item 2; definitions
in git per §5.1). One file per domain object; `common.schema.json` holds the shared
definitions (ids, references, timestamps, content hashes, the tenancy base shapes).

## Conventions

- Dialect: JSON Schema Draft 2020-12. `$id` is `https://sortyard.ai/spec/<file>`; cross-file
  `$ref`s are relative to that base.
- Objects are closed (`unevaluatedProperties: false` / `additionalProperties: false`): a field
  not in the contract is refused. The only open shapes are noted below.
- Every workspace-scoped object carries `workspace_id` from day one (§3.1). Exceptions:
  Installation, Workspace itself, DeploymentConfig (installation-wide), and ResourceEnvelope
  (an embedded value object of ExecutionBinding).
- `x-sortyard-store` annotates the authoritative home of each object, following §5.1:
  `definition` (git, materialised into the DB as immutable content-hashed versions — carries
  `version`), `state` (DB), `config` (live-tunable admin config: Admin UI with audit), and
  `read-model` (recomputable, stores nothing authoritative). `x-sortyard-design-ref` names
  the draft section. Both are annotations; validators ignore them.
- Durations are integer seconds with a `_seconds` suffix; timestamps are RFC 3339
  `date-time`.
- Every schema carries at least one `examples` instance; the test validates each one.

## Object → file

| §3 object | File |
|---|---|
| Installation | installation.schema.json |
| Workspace / Organisation | workspace.schema.json |
| Project | project.schema.json |
| Archetype | archetype.schema.json |
| Repo | repo.schema.json |
| Task | task.schema.json |
| Milestone | milestone.schema.json |
| Decision | decision.schema.json |
| Chain / Run | chain.schema.json |
| StageRun | stage-run.schema.json |
| Escalation | escalation.schema.json |
| Sequence (recorded as SequenceChange) | sequence-change.schema.json; the `sequence` property on Task/Milestone |
| SequencingPolicy | sequencing-policy.schema.json |
| Workflow (a state table or decision policy version in the definition registry, SY-DEC-040) | workflow.schema.json |
| Role / Persona | role.schema.json |
| Lane | lane.schema.json |
| Conductor configuration | conductor-config.schema.json |
| PrioritizationPolicy | prioritization-policy.schema.json |
| GroomingPass | grooming-pass.schema.json |
| Policy (all 11 kinds) | policy.schema.json |
| Agent / Worker | agent.schema.json |
| ContextRecipe | context-recipe.schema.json |
| ExecutionBinding | execution-binding.schema.json |
| ResourceEnvelope | resource-envelope.schema.json |
| Integrator | integrator.schema.json |
| CredentialCustody | credential-custody.schema.json |
| Mirror | mirror.schema.json |
| Extension (Skill / Integration / Sensor / packs) | extension.schema.json |
| Secret (reference only) | secret.schema.json |
| Eval | eval.schema.json |
| EvalRun | eval-run.schema.json |
| Scorecard Battery | scorecard-battery.schema.json |
| ThroughputWindow | throughput-window.schema.json |
| Event Ledger (one Event) | event.schema.json |
| DecisionLog (one entry) | decision-log.schema.json |
| Self-heal | self-heal.schema.json |
| Alert / Finding | alert.schema.json |
| Operator | operator.schema.json |
| RoleBinding | role-binding.schema.json |
| AuditLog (one entry) | audit-log.schema.json |
| DeploymentConfig | deployment-config.schema.json |

Not modelled as separate objects, on purpose: the Conductor itself (a service — its
configuration is the object, §3.4), Tuning (§3.9 calls it the live-editable *subset* of
Policy/Lane config — a view, not a store), Context Assembly and the Auth Broker (services;
their data is ContextRecipe/StageRun packet hashes and CredentialCustody respectively), the
Extension Registry (a location, carried as `registry` on Extension), and Observability export
(a projection of the Event Ledger, configured in DeploymentConfig `otel`).

## Ambiguities in the draft (recorded, not silently resolved)

1. **Draft version.** The task names draft v5 (`~/workspace/harness-reboot/HARNESS-REBOOT-DRAFT-v5.md`),
   which is not reachable from this run. The schemas were transcribed from §3 of the copy in
   meta-harness `projects/sortyard/DESIGN.md`, which is v6 = "v5 plus the tech-stack decision
   (§4a)". §3 should therefore be identical to v5, but that was not diffed.
2. **Project lifecycle.** §3.2 gives `discovery → active → maintain → archived`, then says the
   source's states are `discovery / active / maintain / project-definition` and that `archived`
   does not exist in `repos.yaml`. The enum carries the union
   (`discovery, project-definition, active, maintain, archived`); which ones survive is open.
3. **Repo role casing.** The draft writes "product / GTM / infra"; the enum is lowercase
   `product | gtm | infra`.
4. **Urgent: flag or tier?** §3.5 has both an `urgent_flag` prioritization key and a priority
   tier `urgent`. Task.priority carries both (`tier` and boolean `urgent`); whether the
   `urgent` tier implies the flag is not stated.
5. **Sequence as an object.** §3.3 lists "Sequence / Sequencing" but says it is "not a
   container object; a property of Tasks, Milestones, Workflows and Chains". The recorded
   object is the auditable **SequenceChange** (§3.3a); `sequence` is an integer property on
   Task and Milestone. (Workflow's stage list is gone: a Workflow is now a state table or a
   decision policy, SY-DEC-040.) Chains are not given a separate
   sequence field (their order is the pinned workflow's).
6. **Lane `scope` values.** §3.4 requires an explicit scope distinguishing conductor slots from
   dispatcher lanes but names no values; the enum is `conductor | dispatcher`.
7. **Where the stacked admission caps live.** §3.7b names three levels — lane caps, per-project
   heavy caps, and a cluster heavy cap with a reserved rush slot. Lane carries
   `max_concurrent_chains` and `heavy_job_cap`; the per-project and cluster caps plus the rush
   slot are placed in ConductorConfig `admission`. The draft does not say which object owns them.
   The cluster heavy cap value is deployment-specific (1 / 2 / 4) and has no frozen default.
8. **"Claim lease duration".** §3.4 lists it as conductor config while v3 says "lease"
   terminology was killed (for the credential pool). Kept as `claim_lease_duration_seconds`
   because §3.4 still uses the term; rename is open.
9. **Merge-gate fix rounds.** The post-k3s-harness-#199 fix-round count is marked
   **unverified** in §3.6/§10 (Phase 0 item 1 verifies it). `merge_gate.parameters.fix_rounds`
   exists with no default and no fixed value. Review counts per regime are frozen: conductor
   product PR = 1, design record = 2, mh design chain = 2 (separate sessions, correctness +
   usability).
10. **Policy kinds with unspecified parameters.** `retention`, `handback`, `stall` and
    `escalation` are named in §3.6 without parameters. Their parameter objects carry the
    values the draft states elsewhere (§3.3 revision cap 4, two repair attempts per defect,
    one attempt for "not dispatcher-side", 15-minute redeploy deadline; §3.8 24h self-heal
    re-alert) and are left **open** (extra properties allowed) until defined. All other kinds
    are closed.
11. **Grooming's frontier-only rule as a Policy.** §3.5 says it is "recorded as a Policy on the
    pass", but §3.6's kind list has no grooming kind. It is expressed as a `model_budget` policy
    with `stage_models.<stage>.require_frontier: true`, referenced by GroomingPass
    `frontier_policy_ref`. A dedicated kind may be preferable.
12. **Escalation stall classes.** §3.3 describes them in prose; the enum names are derived:
    `repeated_blocker_no_change`, `infrastructure_failed_twice`, `declared_checks_failed`,
    `illegal_dispatch`, plus the terminal conditions `revision_cap_reached`, `redeploy_failed`,
    `repaired_code_not_running`.
13. **Unbound reason codes.** §3.7b gives examples (`unbound: no approved design_ref`,
    `skill <x>@<v> not installed`, `mirror stale`, `credential pool empty`,
    `dependency <task> has no artifact`). ExecutionBinding freezes them as snake_case codes plus
    a `subject`, and adds codes for the other binding questions the draft lists
    (`dependency_not_done`, `parent_in_backlog`, `need_not_discharged`,
    `secret_ref_unresolvable`, `estate_precondition_missing`, `context_packet_failed`).
    DecisionLog `reason_codes` stay free-text strings because the draft's preview codes
    (`slot held: merging`, `throttled: heavy cap full`, …) are display strings.
14. **Integrator: component or record?** §3.7a describes a component and its fence. The
    schema freezes the component's configuration (fence, landing method, custody, where it
    runs); a per-landing record (proof receipt, both heads) is expected to be an Event, not a
    separate object.
15. **Eval `human` method vs no human gates.** §3.8 allows method `human`; §3.4 forbids a
    `human-gate` executor. Both are transcribed as written; a human eval is evidence, never a
    blocking stage.
16. **Chain, StageRun, Decision, Mirror, Alert, Self-heal, GroomingPass, Operator state
    machines.** Only Task and Project have state machines spelled out in the draft. The state
    enums on the other objects are minimal derivations from the prose and are the most likely
    fields to change.
17. **Archetype status.** "shipped" vs "candidate" is from the prose (§3.2), not a named field.
18. **RoleBinding scope.** §3.9 names the roles but no scope; `workspace | project` is assumed.

## API-defined request fields (`openapi.json`)

A request-body field that is not a §3 schema property is marked `x-sortyard-api-defined: true`
in `openapi.json` and explained here (held by `spec/test_openapi.py`).

- `answer` (`requestItemChange`): the decision a person asks an item's workflow for. It is
  one of the answers of the kernel state table's decision state (`resume`, `rebuild`, `wait`,
  `withdraw` in the shipped table), not a field of a §3 object: items are the workflow kernel's projection
  (HARNESS-V3 section 3.2) and have no §3 schema.
- `stay_entered_at` (`requestItemChange`): the item's `entered_at` as `getItem` gave it with the
  question. The answer is for that stay alone: once the item has left it, 409 `moved`.
- `outcome` (`requestItemChange`): with `change-spec` or `restart`, in place of `spec`: the new outcome alone,
  written into the spec as it is stored.
- `fresh` (`requestItemChange`): with the answer `restart` on a command item, true runs the
  command without the results of the try before it, which it otherwise finds in its results
  folder (sy-command-restart-from-results). On any other request it is refused.
- `reason` (`requestItemChange`): why the change is asked for. It is recorded with the request
  on the item's timeline.
- `project_id`, `title`, `risk_tier`, `milestone_id`, `lane`, `repository`, `base`, `needs`,
  `blocked_by`, `spec` (`admitItem`): what an item is admitted with. Items are the workflow
  kernel's projection (HARNESS-V3 section 3.2) and have no §3 schema, so these are the kernel's
  own fields: the project whose queue lists the item, its title, its risk tier (the key the
  state table's limits are given by), its milestone (a grouping, never an ordering), the lane
  capability file it runs against, its one repository and base branch, the needs it lists
  against that file, the items it is blocked by, and its spec (an `outcome` and at least one
  named `acceptance` test; the rest is handed to the worker as written).
- `replaces` (`admitItem`): an item that ended without merging whose work the admitted item
  takes up (SY-V3-ESCALATION-FREES-SLOT). The items blocked by it are blocked by the new item
  from then on. A kernel field, like the others of `admitItem`: items have no §3 schema.
- `project_id`, `title`, `spec`, `lane`, `repository`, `base`, `risk_tier`, `blocked_by`
  (`createBacklogEntry`, `updateBacklogEntry`): what a backlog entry holds, the fields an
  item is later admitted with (SY-DEC-021). Backlog entries, like items, have no §3 schema:
  they are the tracker's own record of work before admission, not the Phase 1 Task. `lane`,
  `repository`, `base` and `risk_tier` may be null until they are known; `blocked_by` names
  entries or items, and becomes the item's links when it is admitted.
- `milestone` (`createBacklogEntry`, `updateBacklogEntry`): the milestone an entry belongs to,
  a short label (a slug: `a-z`, `0-9` and `-`, 1 to 64 characters) or null for none
  (sy-backlog-milestones, migration 0046). `listBacklog` keeps one milestone when its
  `milestone` query parameter names it. A label, not a record: the legacy `sortyard.milestone`
  table is not consulted. The item admitted from an entry carries it as its `milestone_id`.
- `spec`, `scope`, `blocked_by`, `priority`, `reason` (`amendItem`): a queued item's inputs,
  each given replacing that input whole, and why. Each amendment is a new input version in
  `sortyard.item_input` (migration 0022) beside the write-once `item_spec`; `scope` is the
  item's scope (SY-DEC-040 P10) and `priority` an integer recorded with its inputs.
- `source` (`createBacklogEntry`): where an entry came from, as free text: `native` (the
  default) or an importer's reference such as `plane:WALWARDEN-12`. Fixed at creation. No
  importer lives in this repository.
- `before`, `after`, `to` (`rankBacklogEntry`): where to move an open entry: just before or
  just after another open entry of its project, or `top` or `bottom`. Rank orders open entries
  only; once admitted, an item is ordered by its links alone.
- `reason` (`dropBacklogEntry`): why an entry is dropped. Stored as the entry's `drop_reason` and carried by its audit-log entry and by its ledger
  Event's `facts.reason`.
- `lane`, `repository`, `base`, `risk_tier`, `needs` (`admitBacklogEntry`): what the admission
  of an entry takes instead of the entry's own fields, with the meaning they have in
  `admitItem`. Nothing else of an entry is overridden at admission; it is changed with
  `updateBacklogEntry` first.
- `runner` (`admitBacklogEntry`): the runner the caller admits the entry on (the feeder sends the
  one it chose the entry by). A condition, not an override: an admission whose item would take
  another runner (its spec names none and its lane's default, as the API reads the lane file,
  differs) is refused 409 `runner` before anything is written (sy-runner-defaults-from-lane).
- `agent_role` (`issueServiceAccountToken`): the §7 agent role (`conductor`, `build-worker`,
  `sensor`, `grooming-agent`) the issued service-account token carries. It is a property of the
  token, not of a §3 object: the RoleBinding's `role` names human roles only, and agent roles
  exist as service accounts (§7). Issuance refuses any token set that could both create and
  claim tasks.
- `stage_run_id` (`issueServiceAccountToken`): the StageRun a `build-worker` token is confined
  to, so a worker can claim only its own context packet and submit only its own stage result.
  It scopes the token; no §3 object carries it as a field of the same name on this request.
- `on_behalf_of` (`issueOperatorToken`): the accountable human a break-glass operator token is
  issued for, by name (the CLI's `--on-behalf-of`). Stored on the token, not on a §3 object; the
  token and every AuditLog entry and Event of its actions carry it as `{kind: human, id}`.
- `provider` (`updateProviderConfig`): which agent CLI a stage runs on, `claude` (Claude Code) or `codex` (Codex CLI). Stored in `sortyard.provider_config`; worker Jobs use it where the chart has a `kernel.worker.providers` template for the provider (`applied: true`); otherwise they run `kernel.worker.agents` and the read gives a `reason`.
- `model` (`updateProviderConfig`): the model the provider is asked for, a token of letters, digits and `. _ : / -` (at most 128 characters, no whitespace).
- `effort` (`updateProviderConfig`): the reasoning effort, `low`, `medium` or `high`, or null to leave it to the provider.
- `credential_pin` (`updateStageCredentialSetting`, `updateItemCredentialSetting`): the id of the credential a stage's or an item's runs are pinned to (SY-DEC-028 (3)), or null to unset. Stored whatever it names: a run that may not use it stops with the reason.
- `credential_kind` (`updateStageCredentialSetting`, `updateItemCredentialSetting`): `subscription`, `key` or `prefer_subscription`, or null to unset; the stage's if set, else the item's, else `prefer_subscription`, never merged.
- `files` (`setCredential`, `setPersonalCredential`): a named credential's files, file name to value, exactly the file names of its kind (`CLAUDE_CODE_OAUTH_TOKEN`, `auth.json`, `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`). The value goes to the credential store (`sortyard.secrets`) only and is never read back or stored by the API.
- `revision` (`setCredential`, `setPersonalCredential`; the `revision` query parameter of `removeCredential`): the slot revision the writer read (R3; `sortyard.secrets.revision`): a set credential's as its listing gave it, or a removed name's under the listing's `removed`. Every write is a compare-and-set against it in the database, in the transaction that writes, refused (409 `stale_revision`) when anything wrote or removed the credential since. A write of a credential that is set or was removed that gives none is refused (409 `revision_required`): no writer takes the current revision afresh, and no late write re-creates a removed credential. Only a credential never written takes a write with none. A removal may give one (then it is a compare-and-set too) or none. Each value is a Secret of its own, never modified, which the compare-and-set makes the slot's (`sortyard.secrets.kubernetes`).
- `name` (`startCodexSignIn`, `startClaudeSignIn`): the named credential a sign-in writes, `byos/codex/<name>` or `byos/claude/<name>` in the credential store (owner intent I106: a kind holds any number of named credentials); the name as typed is stored as a slug (lower-cased, spaces and underscores become dashes, other characters dropped, at most 40 characters), and a name with no letters or digits is refused; default `default`. Credentials live in the credential store, not in a §3 object.
- `code` (`submitClaudeSignIn`): the authorize code Claude shows once the person signed in at the sign-in's `authorize_url`. It is handed to the sign-in Job and is neither stored nor answered.
- `account` (`submitClaudeSignIn`): the e-mail address of the Claude account the person signed in with, optional. `claude setup-token` does not say whose account it was, so it is kept as given (`sortyard.sign_in_flow.account`, migration 0060) and listed as the credential's `signed_in_as`; anything not shaped like an e-mail address is refused, unquoted.
- `role` (`changeMemberRole`, `createInvite`): a workspace role, `owner`, `admin`, `member` or
  `viewer` (SY-DEC-028 (2).2). Roles bind to principals through their membership of a workspace
  (`sortyard.workspace_member`, migration 0017); they are not the RoleBinding's operator roles,
  which stay for tokens, so the field is not RoleBinding's `role`.
- `ttl_seconds` (`createInvite`): how long an invite lives, at most 30 days; 7 days when absent.
- `code` (`createInvite`'s answer, `acceptInvite`): the single-use code, given once. Only its
  SHA-256 is stored (`sortyard.workspace_invite`). The invitee redeeming it holds no RoleBinding
  yet, so `acceptInvite` uses its own security scheme, `inviteeAssertion`, with the one role
  `invitee`. That is a sign-in assertion from the auth adapter, carrying a verified second
  factor, and the code is the invitee's other credential. `sortyard.principals.accept_invite(conn,
  workspace_id, code, assertion)` does the redemption, bound to the workspace named.
- `title`, `spec`, `version` (`saveView`): a console view's title, its spec (`{route, a2ui,
  bindings}`, ConsoleView's `spec`, checked by `sortyard.console.views` and the field check before
  it is stored) and the stored version the writer read, required to save over a stored view (409
  otherwise). Views have no §3 schema: they are `sortyard.console_view` rows (migration 0007).
- `prompt`, `base_view_id` (`createViewRequest`): a request for a console view, in words, and the
  view (stored or built-in) it changes, absent or null for a new view. View requests have no §3
  schema: they are `sortyard.console_view_request` rows (migration 0051), answered by the kernel's
  view agent through `sortyard.api.view_requests.record_answer`, never by an API write.
- `direction`, `connector`, `scope`, `project_id`, `settings`, `secrets`, `enabled`, `revision`
  (`putConnection`): a connection of the connector registry (ROADMAP-2026-12-11): its direction
  (`in`, `out` or `tool`; only `out` is accepted yet), the installed adapter it uses (for `out`, an
  entry point of `sortyard.notify_channels`, SY-DEC-042), its scope (`workspace`, or `project` with
  its `project_id`), the adapter's non-secret settings (a flat object of strings; a
  credential-shaped key or value is refused), the names of the secrets the adapter reads (names
  only), whether it is enabled, and the stored revision the writer read, required to write over a
  stored connection (409 otherwise). Connections have no §3 schema: they are
  `sortyard.connection` rows (migration 0047).
- `scope`, `scope_id`, `period`, `limit` (`putBudget`): a budget of SY-DEC-029 (5): its scope
  (`workspace`, or `project` with the project in `scope_id`; `acting_identity` is refused 422 until
  usage names acting identities), its period (`month`, the calendar month in UTC; the only one)
  and its limit, money `{amount, currency}` (the list-price money equivalent) or tokens `{tokens}`
  (input + output), not both. Budgets have no §3 schema: they are `sortyard.budget` rows
  (migration 0050); listBudgets adds the current period's spent, computed on the call.
- `channel`, `address`, `material`, `vendor_name` (`startAddressBinding`), `escalation`,
  `decision` (`setNotifyPreferences`), `limit`, `lease_seconds` (`claimDeliveries`),
  `lease_id`, `outcome`, `delivery_ref`, `error` (`recordDeliveryOutcome`), `notification_id`,
  `answer`, `address`, `interaction` (`submitNotificationAnswer`): notification addresses
  (SY-DEC-042 Build entry 2; `sortyard.api.notify`, migration 0049). A binding's channel, its
  address on it, the channel's material (webpush: the subscription's p256dh and auth) and the
  name the vendor shows; the channels a principal chooses per event kind; how many deliveries
  the notifier claims and for how long; a claimed delivery's lease, outcome, vendor reference
  and error; and the verified answer to a bind notification, with the vendor's interaction id.
  They have no §3 schema: they are rows of the notify tables. The person's operations admit the
  viewer role, which otherwise never mutates: a viewer binds and removes their own delivery
  addresses and sets their own preferences (`test_viewer_never_mutates` names them).
- `kind`, `name`, `rights` (`createActingIdentity`): what an acting identity is (`twin`,
  `agent`, ...; open), its name among its principal's identities, and the rights it may use, a
  subset of its principal's (SY-DEC-028 (2).2). Acting identities have no §3 schema: they are
  `sortyard.acting_identity` rows (migration 0017).

## Idempotency of `POST` operations (`x-sortyard-idempotency`)

Every `POST` operation states what a replayed request does (SY-DEC-036 API-first rule 5),
as `x-sortyard-idempotency: {replay, key, status}`; `spec/test_openapi.py` refuses a `POST`
without it, and `tests/test_api_contract.py` replays every implemented one and holds it to
what it states. `key` is what makes two requests the same request; `status` is the status
the replay answers, one the operation declares (409 for `refused`, a 2xx for the others).
An operation whose replay depends on the body's `state` adds `by_state: {<state>: {replay,
status}}` for the states that differ (`advanceTask`: a replayed advance into `in_progress`
is a stage step and converges, one into `in_review`, `merging` or `done` is refused).
`replay` is one of:

- `returns-existing`: the ledger pattern. The same key changes nothing and answers `status`
  (200) with what is stored under it; `key` says what is compared. `admitItem` answers the
  item as admitted and refuses another body (409, `different_item`); `createBacklogEntry`
  answers the entry as it now stands, after any update or rank (the contract test replays
  it after both), and refuses another create body (409, `different`); `admitBacklogEntry` answers an admitted entry's item as admitted,
  whatever overrides the body names.
- `refused`: the Job-launch pattern. The first request's effect is keyed (a client-supplied
  `id`, a state the path's object moves out of, one flow in flight); a replay finds it and is
  refused (409) with nothing changed, so a client that lost the first response reads the
  object rather than retrying.
- `converges`: the request sets an outcome rather than stepping towards one. A replay is
  accepted (`status`) and recorded as a request of its own (an `event` or `audit_log` row;
  `updated_at` moves), and leaves every stored row's other fields as the first request left
  them; `tests/test_api_contract.py` holds the store to that, not only the answer: the replay
  adds as many `event`/`audit_log` rows as the first request did and nothing else, and moves
  `updated_at` only on rows the first request wrote.
- `repeats`: no key (`key: null`). Every request is a new effect (a token, a request to an
  item's workflow, a landing instruction, a run); a client retries only what it is willing to have twice.
  The contract test holds a replay to adding as many rows to each table as the first request
  did (and, for `requestItemChange`, to signalling the item's workflow once more).
