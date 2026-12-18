# Console, concierge and views

**Checked against:** sortyard `37b8da53` (main, 2026-12-18). **Components:** [11. User interface](../components/11-user-interface.md)
**State:** partial. The console and its built-in views are built; it reads only, except on the settings pages. A view write operation (`saveView`) and a view-request API are served, but the console does not call them yet, so user-defined views (SORTYARD-338) and the concierge (SORTYARD-302, SORTYARD-339) are still not reachable from the console.

The console is a React single-page app the API process serves under `/console/`. Most of what it
shows is **views**: a view is a route, a list of A2UI v1.0 messages that build a surface from
Sortyard's own component catalog, and **bindings** that fill the surface's data model from GET
operations of the API. Fourteen views ship in the package. Six settings pages are hand-built and
are the only screens that write. The **concierge** is the vision's agent that answers people
and routine stops on every surface, only through the API; there is no code for it. See
[concepts: concierge](../concepts.md#platform-vocabulary).

## Boundary

**Inside:** the console bundle and its shell (sign-in screen, navigation, project picker,
routes); the view format and its checks (server and client); the two view reads and the view
write (`saveView`); the view-request API (`createViewRequest`, `listViewRequests`,
`getViewRequest`); the shipped views; the console's component catalog; serving the bundle; the
designs for user-view editing in the console and the concierge.

**Outside:**

| Thing | Owner |
|---|---|
| Sign-in, the session cookie, the CSRF header check, roles | [09 Identity, policy and audit](09-identity-policy-audit.md) |
| Members, role bindings, their tokens and break-glass issue (the Access settings page) | [09 Identity, policy and audit](09-identity-policy-audit.md) |
| Items, backlog, asks and their reads; answering an ask | [08 Task tracker](08-task-tracker.md) |
| Runs, throughput, findings and logs the views show | [04 Job orchestrator](04-job-orchestrator.md), [10 Evidence and doctrine](10-evidence-and-doctrine.md) |
| Provider configuration, API keys, subscription sign-in (settings pages) | [01 Model-provider gateway](01-model-provider-gateway.md), [02 Credential manager](02-credential-manager.md) |
| Workflow definitions (Workflows settings page); views as versioned definitions (designed) | [12 Definitions registry](12-definitions-registry.md) |
| Address bindings and per-event channel preferences (the Notifications settings page) | [07 Notifications and connectors](07-notifications-and-connectors.md) |
| Channels the concierge would speak on (Slack, chat) | [07 Notifications and connectors](07-notifications-and-connectors.md) (designed) |
| Usage and budget numbers for a console page | [11 Budget and capacity](11-budget-and-capacity.md) (designed) |
| Building the bundle into the image | [14 Infrastructure integrations](14-infrastructure-integrations.md) (Dockerfile and CI, SY-DEC-030) |

## Abstractions it provides

### 1. The view format

A view is `{id, title, spec}`; the spec is `{route, a2ui, bindings}`
([`console/views.py`](../../../src/sortyard/console/views.py#L1)). The rules,
checked by [`errors`](../../../src/sortyard/console/views.py#L415):

- `route` is a console route template, e.g. `/projects/{project_id}`, with no repeated
  parameter;
- `a2ui` is a non-empty list of A2UI v1.0 messages, each valid against the vendored message
  schema ([`spec/a2ui/v1_0`](../../../spec/a2ui/v1_0/SOURCE.md)) with components resolved to
  Sortyard's catalog ([`spec/console-catalog.schema.json`](../../../spec/console-catalog.schema.json)).
  Only `createSurface` and `updateComponents` are taken
  ([`MESSAGE_KINDS`](../../../src/sortyard/console/views.py#L66)); the data model comes only from
  bindings. Every surface has a component `root`
  ([`_message_errors`](../../../src/sortyard/console/views.py#L322));
- each binding ([`_binding_errors`](../../../src/sortyard/console/views.py#L357)) names a served
  **GET** operation whose roles include **viewer** ("a view reads as one"), gives every path
  parameter and no parameter the operation does not take, never the workspace; parameter values
  are literals, `{route param}`, or `{now-<hours>h}` (1 to 8760 hours, query only,
  [`NOW_AGO`](../../../src/sortyard/console/views.py#L77)); `refresh_seconds` is 5 to 86400
  ([L69](../../../src/sortyard/console/views.py#L69));
- every value a component shows is a field of the bound operation's 200 response schema
  ([`view_fields.unbound_values`](../../../src/sortyard/console/view_fields.py#L185)); this
  check reads `spec/` from the repository and runs in the tests, not in the service.

The installed API has no `spec/` directory, so the schemas and each operation's query parameters
are packaged as [`console/schemas.json`](../../../src/sortyard/console/schemas.json), rewritten by
`python -m sortyard.console.views` ([`build_bundle`](../../../src/sortyard/console/views.py#L104)).

### 2. The view reads and the view write

| Operation | Roles | Handler | Promise |
|---|---|---|---|
| [listViews](../../../spec/openapi.json#L22068) | admin operator viewer | [`list_views`](../../../src/sortyard/api/views.py#L54) | built-in views (`builtin: true`) then the workspace's stored views; a stored row with a built-in's id replaces it |
| [getView](../../../spec/openapi.json#L22143) | admin operator viewer | [`get_view`](../../../src/sortyard/api/views.py#L64) | the stored row, else the built-in, else 404; an audited read ([`PROTECTED_READS`](../../../src/sortyard/api/routing.py#L294)) |
| [saveView](../../../spec/openapi.json#L22194) | admin operator | [`save_view`](../../../src/sortyard/api/views.py#L96) | stores a spec after the server checks it; 422 with every reason if refused, a new view is version 1, a save of a stored one carries the version it read else 409 |

A view holds no data, so a project-confined token reads every view. A view **write** is now
served: `saveView` ([`save_view`](../../../src/sortyard/api/views.py#L96)) checks the spec with
`views.errors` and the field check `view_fields.unbound_values`
([`_refusals`](../../../src/sortyard/api/views.py#L77)), takes an advisory lock, writes the
`console_view` row and appends a `console_view_version` row with its audit entry and event, all in
one transaction. A write is a **workspace-wide** action
([`workspace_wide`](../../../src/sortyard/api/views.py#L98); 403 `project_scope`). The console
does not call `saveView`: no screen in `console/src` saves a view, so stored rows reach a
workspace only through the API or the CLIs. Built-in files are checked by the test suite
([`builtin_errors`](../../../src/sortyard/console/views.py#L512)), not when served; a file that
cannot be read as a view is skipped and logged
([`builtin_views`](../../../src/sortyard/console/views.py#L498)).

A separate **view-request** API lets a person file a request for a view in words
([`view_requests.py`](../../../src/sortyard/api/view_requests.py#L118)): `createViewRequest`
(admin or operator) stores a pending `prompt`, `listViewRequests` and `getViewRequest` read them.
A request is never a stored view: the kernel's view agent records an answer (a draft spec that
passed the `saveView` check, or failed with every reason), and a person turns an answer into a
view only by calling `saveView`. The console does not call these three either; its only use of the
request routes is the read `getViewRequest` for binding resolution. A prompt or draft holding text
Postgres cannot store (a NUL or a lone surrogate) is refused 422, not written
([`_unstorable`](../../../src/sortyard/api/view_requests.py#L96)).

### 3. The shipped views

Files in [`src/sortyard/console/views/`](../../../src/sortyard/console/views/board.json):

| View | Route | Reads (refresh seconds) |
|---|---|---|
| board | `/board` | `listItemProjects` (30) |
| overview | `/overview/{project_id}` | `getItemThroughput`, `listItemProjects`, `listItems` (30 to 60) |
| project | `/projects/{project_id}` | `listItems`, `listProjectAsks` (30): the "Open asks" table with item, title, state, question, answers, asked |
| chains | `/chains/{project_id}` | `listItems` (30) |
| pickup | `/pickup/{project_id}` | `getPickupPreview` (30) |
| requests | `/requests/{project_id}` | `listBacklog`, `listItems` (30) |
| runs | `/runs/{project_id}` | `listRuns` (30, 60) |
| delivery | `/delivery/{project_id}` | `getItemThroughput`, `listRuns` (30, 60) |
| throughput | `/throughput/{project_id}` | `getItemThroughput` (60) |
| item | `/items/{item_id}` | `getItem`, `listItemRuns`, `getItemFindings`, `listEvalRuns` (30, 60): the item's state, blocked-by/blocks, its chain on a Timeline, review rounds, eval runs |
| evals | `/evals` | `listEvalRuns` (60): every eval run in the workspace, verdict and score |
| decisions | `/decisions` | `listDecisions` (60): the DecisionLog explorer, every decision in the workspace |
| project-decisions | `/projects/{project_id}/decisions` | `listDecisions` with `project_id` (60) |
| item-decisions | `/items/{item_id}/decisions` | `listDecisions` with `task_id` (60): the decisions about the item open now |

The **item** detail view (`/items/{item_id}`) is reachable for the item open now: the shell fills
`{item_id}` from the current item, so the view gets a navigation entry when an item is open and no
entry otherwise ([Shell.tsx](../../../console/src/shell/Shell.tsx#L194)). `item-decisions`, the
DecisionLog explorer for the current item, is reachable the same way. A `#/items/<id>` link (what
a Board card follows) opens the `item` view when a stored or built-in view's route takes it, else
shows a heading with the id and a link back ([Shell.tsx](../../../console/src/shell/Shell.tsx#L323)).

### 4. The component catalog

Twelve components: Column, Row, Card, Heading, Text, Stat, Badge, Chart, Table, Board, Link,
Timeline ([`REGISTRY`](../../../console/src/catalog/registry.ts#L21)). They are the only catalog
the renderer gets, with no functions, so a surface can call nothing
([`catalog`](../../../console/src/catalog/registry.ts#L41)). `tests/test_console_catalog.py`
holds the registry and the schema equal.

### 5. The console shell

- **Frame and sign-in** ([`App`](../../../console/src/App.tsx#L34)): on start it asks
  `GET /v1/session`; a 401 with no token shows the sign-in screen (identity provider button, or
  paste a break-glass token, kept in `sessionStorage` only,
  [`getToken`](../../../console/src/shell/session.ts#L49)).
- **Calls** are same-origin `fetch`. Every call carries `X-Sortyard-Console`
  ([session.ts](../../../console/src/shell/session.ts#L94)), naming whose session the tab
  believes it holds.
- **Navigation** lists the fixed screens Overview and Settings
  ([`NAV_ITEMS`](../../../console/src/shell/nav-items.ts#L6)) and the views from `listViews`.
  A view's entry fills `{project_id}` from the project picker, which is filled by
  `listItemProjects` ([`fetchProjects`](../../../console/src/shell/session.ts#L227)); a view whose
  route needs any other parameter gets no entry ([Shell.tsx](../../../console/src/shell/Shell.tsx#L174)).
  This settles the "Not verified" on [component 11](../components/11-user-interface.md).
- **Routes:** `/console/v/<view_id>/<params…>` names a view outright; otherwise the path is
  matched against view routes, a literal segment beating a parameter
  ([`viewTarget`](../../../console/src/views/runtime.ts#L98)). `#/items/<id>` (where a Board card
  links) opens the `item` view when a view's route `/items/{item_id}` takes it; with no such view
  it falls back to a heading with the id and a link back
  ([Shell.tsx](../../../console/src/shell/Shell.tsx#L323)).
- **The view page** ([`ViewPage`](../../../console/src/views/ViewPage.tsx#L22)) calls `getView`,
  checks the spec again on the client against the catalog the renderer uses
  ([`viewErrors`](../../../console/src/views/runtime.ts#L29)), renders, then reads each binding
  ([`bindingUrl`](../../../console/src/views/runtime.ts#L134)) through all pages up to 20
  ([`MAX_PAGES`](../../../console/src/views/runtime.ts#L167)), again every `refresh_seconds`
  (minimum 5, [`refreshMs`](../../../console/src/views/runtime.ts#L239)). A failed binding shows
  its error in place; the others render. It only ever calls `apiGet`.
- **The Overview** fixed screen is an A2UI surface built in code from the session, showing the
  workspace id ([`overviewMessages`](../../../console/src/shell/Overview.tsx#L8)).
- **Settings** ([`Settings.tsx`](../../../console/src/settings/Settings.tsx#L11)): Providers,
  Subscriptions, API keys, Workflows, Notifications, Access. These are the console's only writes
  (`apiSend`: provider config, credentials, subscription sign-in, definition check and adopt,
  address bindings and channel preferences, member role changes and removals, token issue and
  revoke). **Access** ([`Access.tsx`](../../../console/src/settings/Access.tsx#L477)) shows the
  workspace's members with their roles and each role binding's live tokens, and issues a
  break-glass operator token or a service-account token; an issued token's value is shown once, in
  one dialog, held in that dialog's state only
  ([`ShownOnce`](../../../console/src/settings/Access.tsx#L236)). Changing or removing a member
  needs the person's own signed-in session, not a break-glass token (the API enforces this, see
  [09](09-identity-policy-audit.md)). **Notifications** binds addresses and sets per-event channel
  preferences ([07](07-notifications-and-connectors.md)).

### 6. Serving

[`console_file`](../../../src/sortyard/services/api.py#L192) maps `/console/<path>` to a file
under the bundle, refusing traversal, and answers `index.html` for any path that names no file
(the single-page fallback). An install with no bundle says `console_not_built`
([`_console`](../../../src/sortyard/services/api.py#L368)).

## Abstractions it depends on

| Contract | Provider today |
|---|---|
| A session cookie, the console header check, and a role per caller | [09](09-identity-policy-audit.md): `/v1/auth/*`, [`routing._authorized`](../../../src/sortyard/api/routing.py#L153) |
| GET operations with stable 200 response schemas, paged by `next_cursor` | the API ([`spec/openapi.json`](../../../spec/openapi.json)); data from [08](08-task-tracker.md), [04](04-job-orchestrator.md), [10](10-evidence-and-doctrine.md) |
| The served operation list with roles, to check bindings | [`permissions.OPERATIONS`](../../../src/sortyard/api/permissions.py#L407) ([09](09-identity-policy-audit.md)) |
| An A2UI v1.0 renderer | `@a2ui/react` 0.16.1 and `@a2ui/web_core` ([console/package.json](../../../console/package.json#L12)), React 19 |
| A built bundle in the image | the Dockerfile's console stage and CI (SY-DEC-030), [14](14-infrastructure-integrations.md) |
| A place to store versioned view definitions (designed) | [12 Definitions registry](12-definitions-registry.md) |

## Mechanics

### Data model

| Table | Migration | Notes |
|---|---|---|
| `console_view` | [0007 L12](../../../charts/sortyard/migrations/0007_console_views.sql#L12) | `(workspace_id, id)`, `route` equal to `spec->>'route'`, `version`, `created_by` |
| `console_view_version` | [0007 L31](../../../charts/sortyard/migrations/0007_console_views.sql#L31) | one row per version, append-only ([L45](../../../charts/sortyard/migrations/0007_console_views.sql#L45)) |
| `console_view_request` | [0051](../../../charts/sortyard/migrations/0051_console_view_request.sql#L1) | a filed view request: `prompt`, `base_view_id`, `state`, `answer_spec`, `reasons`, `requested_by` |

`saveView` writes `console_view` and appends a `console_view_version`
([`save_view`](../../../src/sortyard/api/views.py#L96)); `createViewRequest` writes
`console_view_request` ([`view_requests.py`](../../../src/sortyard/api/view_requests.py#L118)). The
console does not call either, so stored view rows reach a workspace only through the API or the
CLIs. Built-in views are package files, not rows. **Not verified:** whether any deployment holds
rows in them.

### Opening a view

```mermaid
sequenceDiagram
    participant B as Browser console
    participant API as API process
    participant DB as Postgres
    B->>API: GET /console/v/project/PROJECT_ID
    API-->>B: index.html, single-page fallback
    B->>API: GET /v1/session with cookie and console header
    API-->>B: workspace, role, actor
    B->>API: listViews and listItemProjects
    API-->>B: built-in and stored views, projects
    B->>API: getView project
    API->>DB: console_view row, else packaged file
    API->>DB: audit_log read entry for the view
    API-->>B: spec with route, a2ui, bindings
    B->>B: viewErrors against the catalog, render surface
    loop each binding, every refresh_seconds
        B->>API: GET listItems or listProjectAsks with project_id
        API-->>B: page, then next pages up to 20
        B->>B: updateDataModel at the binding path
    end
```

### Two checks of one spec

```mermaid
flowchart LR
    S[view spec] --> P[server errors in console/views.py]
    S --> F[field check in view_fields.py]
    S --> C[client viewErrors in runtime.ts]
    P -->|tests only today| T[pytest on built-in files]
    F -->|tests only| T
    C -->|every getView| R[render or refuse]
```

The server check runs before a view is stored: `saveView` refuses a spec `views.errors` or the
field check rejects, 422 with every reason ([`_refusals`](../../../src/sortyard/api/views.py#L77)).
The same check gates a view-request answer. The client check runs on every view the console opens.

### The concierge, as designed

Two designs, neither built:

- **Routine stops by rule** (SORTYARD-302, [`docs/decisions/concierge-routine-stops.md`](../../decisions/concierge-routine-stops.md)):
  a rules engine with a closed list of two stops, `recheck-after-fresh-CI` and
  `continue-after-known-flake`, each a `(cause, matcher, answer)` matched on observed state
  (a new head the worker read back, a check output matching a reviewed flake signature). It
  reads `getItem` and answers with `requestItemChange`, as its own principal; any other stop is
  left for a person. It needs a new flake-signature registry and is gated on the automation
  principal (SORTYARD-307).
- **One concierge on every surface** (SORTYARD-339, meta-harness
  `projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`): in the console on
  every screen, aware of the view, run, item or selection on screen, able to render and save
  views; in channels for notices and one-tap answers. It acts only through the API, under its
  own principal, on behalf of the person asking, with that person's rights capped; a channel
  "yes" and a console click become the same audited action; it re-reads live state before acting
  on a late answer. SORTYARD-302 becomes one of its rule sets.

```mermaid
sequenceDiagram
    participant W as item workflow
    participant Q as concierge, designed
    participant API as API
    participant P as person
    W->>API: item reaches a decision with cause unrelated-failure
    Q->>API: getItem, read cause and answers
    alt cause and matcher in the closed list
        Q->>API: requestItemChange recheck or continue, own principal
        API->>W: signal
    else anything else
        Q-->>P: nothing, the stop stays a person's ask
    end
```

**What today's code would refuse in that design (checked):** `requestItemChange` takes only
`admin` and `operator` ([permissions.py](../../../src/sortyard/api/permissions.py#L133)), the
decision policy grants only those two roles ([`ROLES`](../../../src/sortyard/kernel/policy.py#L35)),
and a service-account token carries an agent role. A concierge holding a service-account token
would get 403 `role`. The existing mechanism that fits "on behalf of the asker, rights capped" is
an acting identity under a person's session ([`act_as`](../../../src/sortyard/api/auth.py#L539)),
which takes the person's role narrowed by the identity's rights. Which one the concierge uses is
open (SORTYARD-307).

## Intended use

- **The owner and leads** watch the board, a project's open asks, the pickup order, runs and
  throughput; they set providers, credentials, subscriptions and workflow definitions in
  Settings. They answer asks and admit work through the API or the CLIs, not the console.
- **Viewers** read every view a viewer's role allows; a view can show nothing a viewer may not
  read.
- **Operators on break-glass** paste a token when sign-in is not configured.
- **Designed:** people fork a built-in view or build a dashboard, and the concierge drafts views
  and answers routine stops.

## Doctrine it carries

- [R7. Reviewer text stays with its item](../doctrine.md#r7-reviewer-text-stays-with-its-item):
  findings reach the console only through redacted reads; no view can bind a write or a
  non-viewer read.
- [R1. One credential, one place](../doctrine.md#r1-one-credential-one-place) and
  [R3. Fenced writes](../doctrine.md#r3-fenced-writes): API keys are write-only in the UI; a pasted
  token stays in `sessionStorage` and is cleared by a 401 for it.
- The designed concierge would carry [R9. No finding is
  dropped](../doctrine.md#r9-no-finding-is-dropped) by leaving every stop outside its list to a
  person.

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| No bundle in the install | `/console/` answers `console_not_built` | no console | no |
| Not signed in, or session expired | 401 on `GET /v1/session` | sign-in screen; "Your session is no longer valid" after expiry | no |
| API or database unreachable | network error, timeout or 5xx | "unavailable" with Retry and Sign out; the token is kept | no |
| Cookie changed to another person's session | 401 `session_changed` | signs out | no |
| `listViews` fails | its status | only Overview and Settings in the navigation | no |
| View id unknown | 404 on `getView` | "No view <id>." | no |
| View spec breaks the client catalog | 200 | "This view cannot be shown: it breaks the console's catalog." with each error | no |
| One binding fails (403 role, 404, 5xx) | that read's problem | the error in place of that binding's data; the rest render | no |
| A list longer than 20 pages | `next_cursor` still set | a "Load more (the next 20 pages)" control | no |
| No project picked, or the project has no items | `listItemProjects` lacks it | project views have no navigation entry | no |
| Stored view row that breaks the rules | served as stored (no server check at read) | refused by the client check | no |
| Item detail asked for (`#/items/<id>`), no `item` view listed | none | a heading and a back link only | no |

## Built vs designed

**Built:** the console shell, sign-in screen, six settings pages (including Access and
Notifications), fourteen views, the catalog, both view checks, `listViews`, `getView`, `saveView`,
the view-request API (`createViewRequest`, `listViewRequests`, `getViewRequest`), single-page
serving.

**Designed only:**

- **SORTYARD-338** `sy-user-views` (Backlog): editing views in the console. The server side is
  built: `saveView` stores a checked view (the test-only field check is part of the write), and
  the view-request API files a prompt the kernel's view agent answers against the same check. What
  remains is the console UI to fork, draft and save, and the concierge that drafts views.
- **SORTYARD-339** `sy-concierge` (Backlog) and **SORTYARD-302** `sy-concierge-routine-stops`
  (Backlog), above. Depends on SORTYARD-307 (Backlog) and, for channels, SORTYARD-335 (Backlog).
- **SORTYARD-340** `sy-asks-inbox` (Backlog): the console inbox with typed asks and their
  renderers, drafts and visible delivery ([08](08-task-tracker.md#built-vs-designed)). Today the
  console shows asks in a table and cannot answer them.
- **SORTYARD-313** `sy-console-usage` (Backlog), **SORTYARD-329** `sy-console-notify-settings`
  (Backlog).
- An item detail view (`item`) and a DecisionLog explorer (`decisions`, `item-decisions`,
  `project-decisions`) are built. An audit view and any console write for items or backlog are not
  built and not on the board as separate entries (**Not verified** beyond the listing in the board
  file).

## Standing alone

Alone, this is a read-only dashboard runtime for any API that publishes an OpenAPI document and
role lists. It could expose: a checked view format (A2UI surfaces from a closed component
catalog, bound only to GET reads a viewer may call, each shown value proven to be a response
field), a renderer that refuses an unchecked view, and route matching with refresh and paging.
It would need from outside: an authenticated, same-origin API with a session cookie and a CSRF
header rule; the operation list with roles and query parameters; response schemas; and, for
user views, a versioned definition store with an audited write. The concierge would be a
separate client of the same API: it needs an identity it may act under, the person-answer
operation, and for channels a connector registry; it does not need the console's code.
