# Notifications and connectors

**Checked against:** sortyard `37b8da53` (main, 2026-12-18). **Components:** [17. Connectors and events](../components/17-connectors-and-events.md), with the CI reads of [4. Synthetics](../components/04-synthetics.md).
**State:** partial. GitHub and CI are built as one hard-wired connector, by polling. The notification channel port, its four adapters (email, Web Push, Slack, Telegram), the dispatcher and the address-binding API are built for the **bind** slice (SY-DEC-042, SORTYARD-320 to 329); the event-driven escalation path (item asks pushed to people) and the connector registry (SORTYARD-335) are still designed only.

This subsystem is how Sortyard talks to the outside world. One connector reads the outside:
GitHub, used as a GitHub App to mint repository-scoped tokens, read checks and pull requests,
update branches and merge; plus a read of githubstatus.com and the failed checks' output for
fix briefs. A second path pushes to people: a **notification channel port** with four adapters,
a **dispatcher** (`sortyard-notify`) outside the kernel, and an **address-binding API** a person
uses to bind a channel and choose channels per event kind. Today it delivers only **bind**
notifications (the message that verifies a channel address); item asks are not yet pushed, so a
person still learns an item waits on them by looking at the console or the API's asks. The design
still adds the event-driven escalation path and **one connector registry** for events in, actions
out and MCP tools into jobs.

## Boundary

Inside:

- The GitHub port and its client ([`lane/github.py`](../../../src/sortyard/lane/github.py)), the App router ([`services/github_apps.py`](../../../src/sortyard/services/github_apps.py)), the CI status read ([`services/ci_status.py`](../../../src/sortyard/services/ci_status.py)), the failed-check reader ([`services/check_output.py`](../../../src/sortyard/services/check_output.py)).
- The adapters built on the port: `ci-adapter`, `merge-adapter`, `RepositoryProbe`.
- The notification channel port ([`notify/ports.py`](../../../src/sortyard/notify/ports.py#L151)), its four adapters (email, Web Push, Slack, Telegram), the dispatcher ([`notify/dispatcher.py`](../../../src/sortyard/notify/dispatcher.py#L268)) and the address-binding API ([`api/notify.py`](../../../src/sortyard/api/notify.py)), for the bind slice.
- The designed event-driven escalation path and the designed connector registry.

Outside:

- Deciding what an outcome means for the item: [workflow management](05-workflow-management.md) and the [job orchestrator](04-job-orchestrator.md).
- Starting work from events and schedules: [triggers and event intake](06-triggers-and-event-intake.md). Connectors feed triggers.
- The asks a notification announces, and answers as item changes: [task tracker](08-task-tracker.md).
- Principals, acting identities, roles and second factor: [identity, policy and audit](09-identity-policy-audit.md).
- Storing a connector's secret (the App key and the notify vendor keys from a mounted secrets directory today; the registry's per-job credentials in the design): [credential manager](02-credential-manager.md).
- The console screens (Settings › Notifications, built): [console, concierge and views](15-console-concierge-views.md).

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
| **CI provider status** | `True` when the Actions component of githubstatus.com is not `operational`, `False` when it is, `None` when the page does not answer. | [`github_actions_outage`](../../../src/sortyard/services/ci_status.py#L19) |
| **Failed check output** | For up to 5 failed checks: conclusion, title, summary and log tail, clipped to a fixed budget, marked as data and never instructions; cached per check run. | [`CheckOutput.failed_output`](../../../src/sortyard/services/check_output.py#L320); table `check_run_read` |

None of this is reachable through the public API. The served operations that show its results
are the item reads: [`getItem`](../../../spec/openapi.json#L16956), [`getItemTimeline`](../../../spec/openapi.json#L17394), [`listItemRuns`](../../../spec/openapi.json#L17495), [`getItemFindings`](../../../spec/openapi.json#L17914).

### Built: the notification channel port (SY-DEC-042)

The port ([`NotifyChannel`](../../../src/sortyard/notify/ports.py#L151)) and four adapters:

| Contract | Promise | Code |
|---|---|---|
| `NotifyChannel.send(address, notification) -> DeliveryRef` | Delivers or raises `DeliveryFailed(reason, retryable)`; never waits for an answer. | [ports.py](../../../src/sortyard/notify/ports.py#L157) |
| `NotifyChannel.receive(request) -> Answer` | Only on an adapter with `inbound` (Slack, Telegram); verifies the vendor's signature; email and Web Push raise `NotInteractive` ([L144](../../../src/sortyard/notify/ports.py#L144)). | [ports.py](../../../src/sortyard/notify/ports.py#L159) |
| `NotifyChannel.edit(ref, update)` | Fills or closes a message; email and Web Push cannot edit (`DeliveryFailed`). | [ports.py](../../../src/sortyard/notify/ports.py#L161) |
| `capabilities(buttons, inbound, edit)` | Email and Web Push have `inbound = false`. | [`ChannelCapabilities`](../../../src/sortyard/notify/ports.py#L117) |
| Adapters as entry points in group `sortyard.notify_channels`, enabled by name (`notify.channels`) | Same pattern as `sortyard.credential_stores` and `sortyard.auth_providers`; the group names `email`, `slack`, `telegram`, `webpush` ([`pyproject.toml`](../../../pyproject.toml#L81)). No vendor SDK in the kernel, API or dispatcher core. | [`loader.py`](../../../src/sortyard/notify/loader.py) |

The **email** adapter ([`EmailChannel`](../../../src/sortyard/notify/adapters/email.py#L156))
dials a real SMTP relay (`smtplib`, STARTTLS or TLS): 7-bit-safe bodies whatever the relay
advertises (RFC 6152, [`LITERAL_POLICY`](../../../src/sortyard/notify/adapters/email.py#L52)), a
literal `List-Unsubscribe` URL header kept to 998 characters unparsed
([`_HeaderPolicy`](../../../src/sortyard/notify/adapters/email.py#L76)), and answer links that
keep every query byte but the `answer` field
([`answer_link`](../../../src/sortyard/notify/adapters/email.py#L133)). It has no inbound and no
edit, so every answer opens the console. The **Web Push** adapter
([`WebPush`](../../../src/sortyard/notify/adapters/webpush.py#L301)) encrypts and POSTs to the
push service (RFC 8291/8292); Slack and Telegram
([`adapters/slack.py`](../../../src/sortyard/notify/adapters/slack.py),
[`adapters/telegram.py`](../../../src/sortyard/notify/adapters/telegram.py)) have inbound answers.

API operations served now (the bind slice, [`api/notify.py`](../../../src/sortyard/api/notify.py)):
`listNotifyChannels`, `startAddressBinding`, `acceptAddressBinding`, `redeemBindingLink`,
`removeAddressBinding`, `listAddressBindings`, `getNotifyPreferences`, `setNotifyPreferences`
(a person's own session only, never an operator or break-glass token); `claimDeliveries`,
`recordDeliveryOutcome`, `submitNotificationAnswer` (the `notifier` machine role,
[`permissions.py`](../../../src/sortyard/api/permissions.py#L238)). The event ledger reads
[`listEvents`](../../../spec/openapi.json#L7144) and [`streamEvents`](../../../spec/openapi.json#L7296)
are served ([`events.py`](../../../src/sortyard/api/events.py#L163)). Still **design, not served:**
`prepareNotifications` and `listUnpreparedStays` (the event-driven preparation of item asks);
`submitNotificationAnswer` serves its bind branch only.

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
| An ordered event stream with resume | [task tracker](08-task-tracker.md) ledger `sortyard.event`; `listEvents` and `streamEvents` are served (admin, operator, viewer, conductor, notifier), [09](09-identity-policy-audit.md) |
| Acting identities of kind `channel`, two-party audit, step-up second factor | [identity, policy and audit](09-identity-policy-audit.md); SY-DEC-028. A proven Slack or Telegram binding gets a `channel` acting identity with the rights the principal holds, behind step-up ([`api/notify.py`](../../../src/sortyard/api/notify.py)) |
| An item change path for answers | [task tracker](08-task-tracker.md): [`requestItemChange`](../../../spec/openapi.json#L19248), [`send_request`](../../../src/sortyard/kernel/item.py#L240) |
| The open asks list a notification announces | [task tracker](08-task-tracker.md): [`listProjectAsks`](../../../spec/openapi.json#L16024), [`kernel/asks.py`](../../../src/sortyard/kernel/asks.py) |

## Mechanics

### Data model (built)

- `sortyard.check_run_read` ([`0016_check_run_read.sql`](../../../charts/sortyard/migrations/0016_check_run_read.sql#L7)): a failed check run's log tail and failure, by repository and run id, read once.
- `sortyard.check_run_duration` ([`0024_check_run_duration.sql`](../../../charts/sortyard/migrations/0024_check_run_duration.sql#L13)): each completed wanted check's seconds; sets the checking limit at admission.
- Stay detail keys the adapters keep across restarts: `refusals` (merge), `unmergeable` and `output_unread` counts ([`lane/github.py`](../../../src/sortyard/lane/github.py#L87)).
- Installation ids are cached in process memory only ([L328](../../../src/sortyard/lane/github.py#L328)) and dropped on a failed mint.

### Data model (built, SY-DEC-042)

- The outbox ([`0045_notify_outbox.sql`](../../../charts/sortyard/migrations/0045_notify_outbox.sql#L1)):
  a durable row written in the transaction of the ledger Event it announces (SORTYARD-320).
- Address bindings, preferences, notifications and deliveries
  ([`0049_notify_addresses.sql`](../../../charts/sortyard/migrations/0049_notify_addresses.sql#L1)):
  `notify_binding`, `notify_preference`, `notification`, `notify_delivery`,
  `notify_delivery_attempt` ([`api/notify.py`](../../../src/sortyard/api/notify.py#L1)). Bindings
  move `pending` → `proven` → `live`, `live` → `failing` on a permanent delivery outcome; a
  preference is opt-in, default no channel.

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

### Built path: binding a channel and delivering the bind notification

```mermaid
sequenceDiagram
    participant P as person (console session)
    participant API as sortyard-api
    participant D as sortyard-notify dispatcher
    participant V as channel vendor
    P->>API: startAddressBinding channel and address
    API->>API: binding pending, one pending bind delivery
    D->>API: claimDeliveries, notifier token, under a lease
    D->>V: adapter send, the bind notification
    D->>API: recordDeliveryOutcome sent, retryable or permanent
    alt email or webpush
        P->>API: redeemBindingLink, the secret link opened in the session
        API->>API: binding proven
    else slack or telegram
        P->>V: tap confirm
        V->>D: inbound request, signed
        D->>API: submitNotificationAnswer confirm, binding proven
    end
    P->>API: acceptAddressBinding, binding live
```

The dispatcher is its own Deployment (`notify.enabled`) outside the counted packages
([(5).1](../../../DECISIONS.md#L5963)); it authenticates with the `notifier` role and is never
given an operator token ([(5).4](../../../DECISIONS.md#L6073)). This slice delivers bind
notifications only; the event-driven escalation path below is **not built**.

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

Key rules from the design, for the escalation path still to build: one-tap answers only move work
forward or hold it; withdraw, credential and role changes open the console and need a fresh second
factor ([context](../../../DECISIONS.md#L4670)); blast radius of a compromised dispatcher is
written down ([(5).5](../../../DECISIONS.md#L6089)).

```mermaid
stateDiagram-v2
    [*] --> pending: startAddressBinding in a console session
    pending --> proven: link redeemed (email, webpush) or address confirmed (slack, telegram)
    proven --> live: acceptAddressBinding by the principal
    live --> failing: a permanent delivery outcome
    live --> revoked: removeAddressBinding (or remove_member)
    failing --> revoked
    revoked --> [*]
```

(Binding states from `api/notify.py`; built for the bind slice.)

## Intended use

- **Kernel and owners:** every GitHub write (branch update, merge, close) and read goes through the port, as the App that serves the repository.
- **Red-main** reads default-branch runs through the same router ([triggers](06-triggers-and-event-intake.md)).
- **Operators:** configure Apps in `kernel.github` ([`values.yaml`](../../../charts/sortyard/values.yaml#L302)); turn the dispatcher on with `notify.enabled` and pick channels with `notify.channels` ([`values.yaml`](../../../charts/sortyard/values.yaml#L391)).
- **People:** bind a channel address and choose channels per event kind in the console (Settings › Notifications, [15](15-console-concierge-views.md)), through their own signed-in session.
- **Designed:** item asks pushed to a bound channel as one-tap answers (the event-driven path); the concierge's channels ride the registry (SORTYARD-339).

## Doctrine it carries

- [R1](../doctrine.md#r1-one-credential-one-place) and [R2](../doctrine.md#r2-use-is-evidence-not-inference): the registry's per-job credential model ("resolved per job … exactly one chosen credential, sealed use evidence") is still designed. Not applied to the App key or the notify vendor keys today; the notify adapters read their secrets from a mounted secrets directory ([`loader.py`](../../../src/sortyard/notify/loader.py#L42)).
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
| An escalation nobody sees | the ask is in `listProjectAsks`; no item ask is pushed yet (bind slice only) | only if someone looks | no |
| A bind delivery fails permanently | `recordDeliveryOutcome permanent`; the binding goes `failing` | the Notifications page shows it | no |

## Built vs designed

Built: the GitHub port and App client (SY-DEC-008), several Apps (SY-DEC-022), `ci-adapter`,
`merge-adapter`, repository probe, CI status read, failed-check reader, contract fixtures under
[`tests/contracts/github`](../../../tests/contracts/github). The notification channel port and its
four adapters (email, Web Push, Slack, Telegram); the adapters loader; the dispatcher
(`sortyard-notify`); the address-binding API (bindings and preferences); the outbox; the event
ledger reads (`listEvents`, `streamEvents`); the console Notifications page.

| Board | Entry | State |
|---|---|---|
| SORTYARD-320 | `sy-notify-outbox`: durable outbox | built (migration 0045) |
| SORTYARD-321 | `sy-adapters-loader`: one loader for entry-point adapters | built ([`loader.py`](../../../src/sortyard/notify/loader.py)) |
| SORTYARD-322 | `sy-notify-dispatcher`: the `sortyard-notify` service | built, bind slice ([`dispatcher.py`](../../../src/sortyard/notify/dispatcher.py#L268)) |
| SORTYARD-323 | `sy-notify-addresses-api`: bindings and preferences | built ([`api/notify.py`](../../../src/sortyard/api/notify.py), migration 0049) |
| SORTYARD-324 | `sy-notify-answer-api`: answers become two-party item changes; also serves `listEvents`/`streamEvents` | part built: `listEvents`/`streamEvents` and the bind answer are served; the item-ask answer path is not |
| SORTYARD-325 | `sy-notify-email` (SMTP) | built ([`email.py`](../../../src/sortyard/notify/adapters/email.py#L156)) |
| SORTYARD-326 | `sy-notify-slack` | built ([`slack.py`](../../../src/sortyard/notify/adapters/slack.py)) |
| SORTYARD-327 | `sy-notify-telegram` | built ([`telegram.py`](../../../src/sortyard/notify/adapters/telegram.py)) |
| SORTYARD-328 | `sy-notify-webpush` | built ([`webpush.py`](../../../src/sortyard/notify/adapters/webpush.py#L301)) |
| SORTYARD-329 | `sy-console-notify-settings` | built ([`Notifications.tsx`](../../../console/src/settings/Notifications.tsx)) |
| SORTYARD-335 | `sy-connector-registry`: events in, actions out, tools into jobs | designed (roadmap note 2026-12-11) |

Still designed only: the **event-driven escalation path** that pushes an item ask to a bound
channel (`prepareNotifications`, `listUnpreparedStays`, the item branch of
`submitNotificationAnswer`); a webhook receiver for GitHub (the inbound path exists only for Slack
and Telegram answers); MCP tool access for jobs; actions out other than GitHub; the connector
registry. SY-DEC-042 leaves out digests, quiet hours, escalation chains, free-text replies and
other event kinds such as spend or red main ([Not here](../../../DECISIONS.md#L6398)).

## Standing alone

The GitHub connector already stands behind a port: anything that implements
[`GitHub`](../../../src/sortyard/lane/github.py#L220) can replace it, and the router is a thin
wrapper. As a separate service it would need a secret store for App keys, a cache for check
reads, and a caller that polls. The notification service already stands behind the
[`NotifyChannel`](../../../src/sortyard/notify/ports.py#L151) port and the `notifier`-role API: it
needs from outside an ordered, resumable event read (`streamEvents`, served), an API that prepares
groups and picks recipients (the bind rows today, item asks still to come), acting identities for
channel bindings, and a secret store for vendor keys. It exposes delivery, verified inbound
answers, and message edits. The registry would add a
common shape for all three directions so triggers, notifications and job tools share one list
of connections and one credential path.
