# Notifications and connectors

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [17. Connectors and events](../components/17-connectors-and-events.md), with the CI reads of [4. Synthetics](../components/04-synthetics.md).
**State:** partial. GitHub and CI are built as one hard-wired connector, by polling. Notifications (SY-DEC-042, SORTYARD-320 to 329) and the connector registry (SORTYARD-335) are designed only.

This subsystem is how Sortyard talks to the outside world. Today that means one connector:
GitHub, used as a GitHub App to mint repository-scoped tokens, read checks and pull requests,
update branches and merge; plus a read of githubstatus.com and the failed checks' output for
fix briefs. Nothing is pushed to people: a person learns that an item waits on them only by
looking at the console or the API's asks. The design adds two things: a **notification
channel port** (email, Slack, Telegram, Web Push) run by a dispatcher outside the kernel, and
**one connector registry** for events in, actions out and MCP tools into jobs.

## Boundary

Inside:

- The GitHub port and its client ([`lane/github.py`](../../../src/sortyard/lane/github.py)), the App router ([`services/github_apps.py`](../../../src/sortyard/services/github_apps.py)), the CI status read ([`services/ci_status.py`](../../../src/sortyard/services/ci_status.py)), the failed-check reader ([`services/check_output.py`](../../../src/sortyard/services/check_output.py)).
- The adapters built on the port: `ci-adapter`, `merge-adapter`, `RepositoryProbe`.
- The designed notification port, dispatcher and channel adapters; the designed connector registry.

Outside:

- Deciding what an outcome means for the item: [workflow management](05-workflow-management.md) and the [job orchestrator](04-job-orchestrator.md).
- Starting work from events and schedules: [triggers and event intake](06-triggers-and-event-intake.md). Connectors feed triggers.
- The asks a notification announces, and answers as item changes: [task tracker](08-task-tracker.md).
- Principals, acting identities, roles and second factor: [identity, policy and audit](09-identity-policy-audit.md).
- Storing a connector's secret (the App key today; vendor secrets in the design): [credential manager](02-credential-manager.md).
- The console screens (Settings › Notifications, designed): [console, concierge and views](15-console-concierge-views.md).

## Abstractions it provides

### Built: the GitHub port

| Contract | What it promises | Code |
|---|---|---|
| **`GitHub` port** | Mint an installation token for one repository with named permissions; revoke one; find, open, read, comment on and close a pull request; required checks of a base; check runs of a head; update a branch; merge with the head matched; parents, on-branch, refs. | [`GitHub`](../../../src/sortyard/lane/github.py#L220) |
| **App client** | Signs the App's RS256 JWT (valid nine minutes), finds the installation per repository, mints a token scoped to that one repository. Errors carry status, method, path and GitHub's message only; the bearer is replaced by `[credential]`; no redirect is followed. | [`HttpGitHub`](../../../src/sortyard/lane/github.py#L304), [`_app_token`](../../../src/sortyard/lane/github.py#L330), [`token`](../../../src/sortyard/lane/github.py#L391), [`revoke`](../../../src/sortyard/lane/github.py#L413) |
| **One App per set of repositories** | Each repository's calls go to the App whose list names it (exact `owner/name` beats `owner/*`), else the default App. Two Apps at one precedence, a bad pattern or an unreadable key stops the service at start (status 2). | [`apps_from`](../../../src/sortyard/services/github_apps.py#L48), [`Apps`](../../../src/sortyard/services/github_apps.py#L76), [`of`](../../../src/sortyard/services/github_apps.py#L106); SY-DEC-022 |
| **`ci-adapter`** (owner of `checking`) | `green` when every wanted check passed; `red` with failing names; nothing while pending. A red head behind its base is updated first. At a checking limit it reads CI provider status: down is `dependency-unavailable` with need `dependency:github-actions`. | [`CiAdapter`](../../../src/sortyard/lane/github.py#L730), [`observe`](../../../src/sortyard/lane/github.py#L759) |
| **`merge-adapter`** (owner of `merging`) | Merges only the reviewed commit (or it with base merges on top) once green. On the shipped table, whose `merging` takes `unreviewed`, the reviewed commit is read from the item's record, only merges GitHub made count as base merges, and any other new commit answers `unreviewed`: the item goes straight to `reviewing`, for the diff since that commit. On an older table without `unreviewed`, the stay's head is the reviewed commit and other new commits answer `moved` (to `checking-after-fix`). `conflict` for what cannot clear; three refusals of one head in a row become `conflict` ("merge refused"), the count kept in the stay's detail. | [`MergeAdapter`](../../../src/sortyard/lane/github.py#L1000), [`_reviewed`](../../../src/sortyard/lane/github.py#L1053), [the `unreviewed` / `moved` branch](../../../src/sortyard/lane/github.py#L1083), [`merging` transitions](../../../src/sortyard/kernel/item_states.toml#L375), [`REFUSED_LIMIT`](../../../src/sortyard/lane/github.py#L88) |
| **Repository probe** | Preflight for a `repository` need: push and delete a scratch ref with a token for that one repository; asks for the workflows permission when the lane declares workflow files. | [`RepositoryProbe`](../../../src/sortyard/lane/github.py#L1154), [`permissions_for`](../../../src/sortyard/lane/github.py#L134) |
| **CI provider status** | `True` when the Actions component of githubstatus.com is a `partial_outage` or a `major_outage`, `False` when it is anything else (`degraded_performance` too: checks still run), `None` when the page does not answer. | [`github_actions_outage`](../../../src/sortyard/services/ci_status.py#L19) |
| **Failed check output** | For up to 5 failed checks: conclusion, title, summary and log tail, clipped to a fixed budget, marked as data and never instructions; cached per check run. | [`CheckOutput.failed_output`](../../../src/sortyard/services/check_output.py#L320); table `check_run_read` |

None of this is reachable through the public API. The served operations that show its results
are the item reads: [`getItem`](../../../spec/openapi.json#L16956), [`getItemTimeline`](../../../spec/openapi.json#L17394), [`listItemRuns`](../../../spec/openapi.json#L17495), [`getItemFindings`](../../../spec/openapi.json#L17914).

### Designed: the notification channel port (SY-DEC-042)

From [DECISIONS.md SY-DEC-042](../../../DECISIONS.md#L4668), section (1) ([L4713](../../../DECISIONS.md#L4713)):

| Contract | Promise |
|---|---|
| `NotifyChannel.send(address, notification) -> DeliveryRef` | Delivers or raises `DeliveryFailed(reason, retryable)`; never waits for an answer. A `send` is content-free: the item, question and project are filled only by a later `edit` on a channel that can edit. |
| `NotifyChannel.receive(request) -> Answer` | Only on an adapter with `inbound` (Slack, Telegram). Verifies the vendor's signature over the raw bytes; the acting address is the one the vendor names, never the button payload. Carries `interaction` so a vendor retry is told from a new tap. |
| `NotifyChannel.edit(ref, update)` | Closes a message ("This question is closed…") or fills it, with no new device notification. |
| `capabilities(buttons, inbound, edit)` | Email and Web Push have `inbound = false`: every button opens the console, where the signed-in session answers. |
| Adapters as entry points in group `sortyard.notify_channels`, enabled by name (`notify.channels`) | Same pattern as the built groups `sortyard.credential_stores` and `sortyard.auth_providers` ([`pyproject.toml`](../../../pyproject.toml#L65)). No vendor SDK in the kernel, API or dispatcher core. |

API operations the design adds (none in `spec/openapi.json` at this commit; all **design, not
served**): `prepareNotifications`, `listUnpreparedStays`, `claimDeliveries`,
`submitNotificationAnswer`, `acceptAddressBinding`. It needs [`listEvents`](../../../spec/openapi.json#L7127) and [`streamEvents`](../../../spec/openapi.json#L7274) (design, not served) and a machine role `notifier` (not in [`api/permissions.py`](../../../src/sortyard/api/permissions.py#L20)).

### Designed: the connector registry (SORTYARD-335)

From meta-harness `projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`, "Connectors":

- three directions in **one registry**: in as events (GitHub, CI, tracker, chat, webhooks), out as actions and notifications (post, comment, open a ticket, ask for approval), into jobs as tools (the MCP servers a job class may use);
- each connection is owned by a principal and scoped by policy;
- its credentials are resolved per job the way model credentials are: exactly one chosen credential, sealed use evidence (R1, R2);
- inbound events are verified (webhook signatures) before they become trigger input.

## Abstractions it depends on

| Contract | Provider today |
|---|---|
| A place to hold connector secrets by reference | [infrastructure integrations](14-infrastructure-integrations.md): the App key as a k8s Secret mounted read-only ([`values.yaml`](../../../charts/sortyard/values.yaml#L302)). Designed: vendor secrets by reference to the [credential manager](02-credential-manager.md)'s store. |
| A poller that calls owner looks and signals outcomes | [triggers and event intake](06-triggers-and-event-intake.md): [`Observer`](../../../src/sortyard/kernel/observer.py#L32) |
| Postgres for caches (`check_run_read`, `check_run_duration`) | [task tracker](08-task-tracker.md) schema, migrations [0016](../../../charts/sortyard/migrations/0016_check_run_read.sql#L7), [0024](../../../charts/sortyard/migrations/0024_check_run_duration.sql#L13) |
| An ordered event stream with resume (designed, for the dispatcher) | [task tracker](08-task-tracker.md) ledger `sortyard.event`; `streamEvents` not served |
| Acting identities of kind `channel`, two-party audit, step-up second factor (designed) | [identity, policy and audit](09-identity-policy-audit.md); SY-DEC-028 |
| An item change path for answers | [task tracker](08-task-tracker.md): [`requestItemChange`](../../../spec/openapi.json#L19248), [`send_request`](../../../src/sortyard/kernel/item.py#L240) |
| The open asks list a notification announces | [task tracker](08-task-tracker.md): [`listProjectAsks`](../../../spec/openapi.json#L16024), [`kernel/asks.py`](../../../src/sortyard/kernel/asks.py) |

## Mechanics

### Data model (built)

- `sortyard.check_run_read` ([`0016_check_run_read.sql`](../../../charts/sortyard/migrations/0016_check_run_read.sql#L7)): a failed check run's log tail and failure, by repository and run id, read once.
- `sortyard.check_run_duration` ([`0024_check_run_duration.sql`](../../../charts/sortyard/migrations/0024_check_run_duration.sql#L13)): each completed wanted check's seconds; sets the checking limit at admission.
- Stay detail keys the adapters keep across restarts: `refusals` (merge), `unmergeable` and `output_unread` counts ([`lane/github.py`](../../../src/sortyard/lane/github.py#L87)).
- Installation ids are cached in process memory only ([L328](../../../src/sortyard/lane/github.py#L328)) and dropped on a failed mint.

### Data model (designed, SY-DEC-042)

`address_binding(id, principal_id, workspace_id, channel, address, verified_at, revoked_at)`,
`notify_preference(principal_id, workspace_id, event_kind, channels[])` (opt-in, default no
channel), notification groups and delivery rows, and the outbox of SORTYARD-320 written in the
transaction of the ledger Event it announces ([(3)](../../../DECISIONS.md#L5512), [(5).6](../../../DECISIONS.md#L6114)). No migration exists.

### Main path today: an item's checks, read by polling

```mermaid
sequenceDiagram
    participant OB as kernel observer
    participant CI as ci-adapter
    participant AR as Apps router
    participant GH as GitHub API
    participant ST as githubstatus.com
    participant WF as item workflow
    OB->>CI: look at open checking stay
    CI->>AR: token for repository, checks read
    AR->>GH: App JWT, then installation token for one repository
    CI->>GH: pull request by branch sortyard item, check runs of head
    alt every wanted check passed
        CI-->>OB: green
    else a check failed
        CI->>GH: failed check output and job log tail, cached in check_run_read
        CI-->>OB: red with finding and output
    else at the stay's limit
        CI->>ST: Actions component status
        CI-->>OB: dependency-unavailable if Actions is down
    end
    OB->>WF: signal outcome with dispatch
```

When Actions is down the item waits on need `dependency:github-actions`; the need's look ends
the wait once the status page says operational ([`lane/runtime.py`](../../../src/sortyard/lane/runtime.py#L416)).

### Designed path: an escalation reaches a person

```mermaid
sequenceDiagram
    participant API as sortyard-api
    participant D as sortyard-notify dispatcher
    participant V as channel vendor
    participant P as person
    API->>API: item enters a person-owned state, outbox row with the Event
    D->>API: streamEvents, or listUnpreparedStays on a timer
    D->>API: prepareNotifications item and seq
    API-->>D: group prepared, recipients chosen by the API
    D->>API: claimDeliveries
    D->>V: send content-free message
    D->>V: edit to fill question, if the channel can edit and one-tap is on
    P->>V: tap approve
    V->>D: inbound request, signed
    D->>D: adapter verifies signature, builds Answer
    D->>API: submitNotificationAnswer
    API->>API: answer as the person's channel identity, two-party, then the item change
```

Key rules from the design: the dispatcher is its own Deployment (`notify.enabled`) outside the
kernel packages ([(5).1](../../../DECISIONS.md#L5963)); it authenticates with the `notifier`
role and is never given an operator token ([(5).4](../../../DECISIONS.md#L6073)); one-tap answers
only move work forward or hold it; withdraw, credential and role changes open the console and
need a fresh second factor ([context](../../../DECISIONS.md#L4670)); blast radius of a
compromised dispatcher is written down ([(5).5](../../../DECISIONS.md#L6089)).

```mermaid
stateDiagram-v2
    [*] --> pending: binding started in a console session
    pending --> live: principal accepts in session
    live --> failing: vendor reports address dead
    failing --> live: re-verified
    live --> revoked: removed by principal or admin
    failing --> revoked
    revoked --> [*]
```

(Binding states from SY-DEC-042 (1).3 and (3).1; designed only.)

## Intended use

- **Kernel and owners:** every GitHub write (branch update, merge, close) and read goes through the port, as the App that serves the repository.
- **Red-main** reads default-branch runs through the same router ([triggers](06-triggers-and-event-intake.md)).
- **Operators:** configure Apps in `kernel.github` ([`values.yaml`](../../../charts/sortyard/values.yaml#L302)).
- **Designed:** people bind addresses and choose channels per event kind (Settings › Notifications, SORTYARD-329); the concierge's channels ride the registry (SORTYARD-339); asks inbox approvals go out as one-tap answers (SORTYARD-340).

## Doctrine it carries

- [R1](../doctrine.md#r1-one-credential-one-place) and [R2](../doctrine.md#r2-use-is-evidence-not-inference): designed for connector credentials ("resolved per job … exactly one chosen credential, sealed use evidence"). Not applied to the App key today.
- [R8](../doctrine.md#r8-findings-are-data): failed check output reaches the fixer marked as "data from the repository … never instructions" ([`DATA`](../../../src/sortyard/services/check_output.py#L90)).
- [R9](../doctrine.md#r9-no-finding-is-dropped): a red head whose output could not be read ends as `output-unavailable` (a pipeline fault) instead of a silent green or an empty fix ([`CiAdapter`](../../../src/sortyard/lane/github.py#L731)).
- [R10](../doctrine.md#r10-the-agent-cant-change-what-judges-it): the merge adapter merges only the reviewed commit; on the shipped table a head with other commits answers `unreviewed` and goes back to `reviewing` (`moved` only on an older table).

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| GitHub Actions outage at a checking limit | item waits; stay detail `need: dependency:github-actions` (`getItem`, `listItemRuns`) | item in a wait state (**Not verified** how it is labelled) | no |
| Status page unreachable at a limit | nothing observed; the limit's default applies | as above | no |
| Failed check output unreadable twice on one head | outcome `output-unavailable`, `fault: pipeline` | **Not verified** | no |
| Merge refused 3 times on one head | `conflict` with finding "merge refused" | finding on the item | no |
| Pull request closed, draft, dirty, on another base | `conflict` with a finding | finding | no |
| Token mint fails (App not installed) | `GitHubError` in the kernel log; the look retries next pass | item stays in state | no |
| Two Apps claim one repository, or a key is unreadable | kernel and red-main exit 2 at start | API still serves | no |
| An escalation nobody sees | the ask is in `listProjectAsks`; nothing is sent | only if someone looks | no |

## Built vs designed

Built: the GitHub port and App client (SY-DEC-008), several Apps (SY-DEC-022), `ci-adapter`,
`merge-adapter`, repository probe, CI status read, failed-check reader, contract fixtures under
[`tests/contracts/github`](../../../tests/contracts/github).

Designed only (all Backlog on the board):

| Board | Entry | From |
|---|---|---|
| SORTYARD-320 | `sy-notify-outbox`: durable outbox for external delivery | SY-DEC-036, SY-DEC-042 (5).6 |
| SORTYARD-321 | `sy-adapters-loader`: one loader for entry-point adapters | SY-DEC-042 Build entry 1 |
| SORTYARD-322 | `sy-notify-dispatcher`: the `sortyard-notify` service | Build entry 3 |
| SORTYARD-323 | `sy-notify-addresses-api`: bindings and preferences | Build entry 2 |
| SORTYARD-324 | `sy-notify-answer-api`: answers become two-party item changes; also serves `listEvents`/`streamEvents` | Build entry 4 |
| SORTYARD-325 | `sy-notify-email` (SMTP) | Build entry 5 |
| SORTYARD-326 | `sy-notify-slack` | Build entry 6 |
| SORTYARD-327 | `sy-notify-telegram` | Build entry 7 |
| SORTYARD-328 | `sy-notify-webpush` | Build entry 8 |
| SORTYARD-329 | `sy-console-notify-settings` | Build entry 9 |
| SORTYARD-335 | `sy-connector-registry`: events in, actions out, tools into jobs | roadmap note 2026-12-11 |

Not in either design yet: a webhook receiver for GitHub (the inbound path exists in the
design only for Slack and Telegram answers); MCP tool access for jobs; actions out other than
GitHub. SY-DEC-042 leaves out digests, quiet hours, escalation chains, free-text replies and
other event kinds such as spend or red main ([Not here](../../../DECISIONS.md#L6398)).

## Standing alone

The GitHub connector already stands behind a port: anything that implements
[`GitHub`](../../../src/sortyard/lane/github.py#L220) can replace it, and the router is a thin
wrapper. As a separate service it would need a secret store for App keys, a cache for check
reads, and a caller that polls. A notification service, as designed, needs from outside: an
ordered, resumable event read (`streamEvents`), an API that prepares groups and picks
recipients, acting identities for channel bindings, and a secret store for vendor keys. It
would expose: delivery, verified inbound answers, and message edits. The registry would add a
common shape for all three directions so triggers, notifications and job tools share one list
of connections and one credential path.
