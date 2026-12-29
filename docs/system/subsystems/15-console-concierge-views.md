# Console, concierge and views

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [11. User interface](../components/11-user-interface.md)
**State:** partial. The console and its built-in views are built; it reads only, except on the settings pages and an ask's page, where a person answers. User-defined views (SORTYARD-338) and the concierge (SORTYARD-302, SORTYARD-339) are designed only.

The console is a React single-page app the API process serves under `/console/`. Most of what it
shows is **views**: a view is a route, a list of A2UI v1.0 messages that build a surface from
Sortyard's own component catalog, and **bindings** that fill the surface's data model from GET
operations of the API. Nine views ship in the package. The frame, Home, the Inbox with an ask's page, the
Item screen and the settings pages are hand-built; only an ask's page and the settings pages write.
The **concierge** is the vision's agent that answers people
and routine stops on every surface, only through the API; there is no code for it. See
[concepts: concierge](../concepts.md#platform-vocabulary).

## Boundary

**Inside:** the console bundle and its shell (sign-in screen, navigation, project picker,
routes); the view format and its checks (server and client); the two view reads; the shipped
views; the console's component catalog; serving the bundle; the designs for user views and the
concierge.

**Outside:**

| Thing | Owner |
|---|---|
| Sign-in, the session cookie, the CSRF header check, roles | [09 Identity, policy and audit](09-identity-policy-audit.md) |
| Items, backlog, asks and their reads; what an answer does to the item | [08 Task tracker](08-task-tracker.md) |
| Runs, throughput, findings and logs the views show | [04 Job orchestrator](04-job-orchestrator.md), [10 Evidence and doctrine](10-evidence-and-doctrine.md) |
| Provider configuration, API keys, subscription sign-in (settings pages) | [01 Model-provider gateway](01-model-provider-gateway.md), [02 Credential manager](02-credential-manager.md) |
| Workflow definitions (Workflows settings page); views as versioned definitions (designed) | [12 Definitions registry](12-definitions-registry.md) |
| Channels the concierge would speak on (Slack, email, chat) | [07 Notifications and connectors](07-notifications-and-connectors.md) (designed) |
| Usage and budget numbers for a console page | [11 Budget and capacity](11-budget-and-capacity.md) (designed) |
| Building the bundle into the image | [14 Infrastructure integrations](14-infrastructure-integrations.md) (Dockerfile and CI, SY-DEC-030) |

## Abstractions it provides

### 1. The view format

A view is `{id, title, spec}`; the spec is `{route, a2ui, bindings}`
([`console/views.py`](../../../src/sortyard/console/views.py#L1)). The rules,
checked by [`errors`](../../../src/sortyard/console/views.py#L388):

- `route` is a console route template, e.g. `/projects/{project_id}`, with no repeated
  parameter;
- `a2ui` is a non-empty list of A2UI v1.0 messages, each valid against the vendored message
  schema ([`spec/a2ui/v1_0`](../../../spec/a2ui/v1_0/SOURCE.md)) with components resolved to
  Sortyard's catalog ([`spec/console-catalog.schema.json`](../../../spec/console-catalog.schema.json)).
  Only `createSurface` and `updateComponents` are taken
  ([`MESSAGE_KINDS`](../../../src/sortyard/console/views.py#L65)); the data model comes only from
  bindings. Every surface has a component `root`
  ([`_message_errors`](../../../src/sortyard/console/views.py#L297));
- each binding ([`_binding_errors`](../../../src/sortyard/console/views.py#L332)) names a served
  **GET** operation whose roles include **viewer** ("a view reads as one"), gives every path
  parameter and no parameter the operation does not take, never the workspace; parameter values
  are literals, `{route param}`, or `{now-<hours>h}` (1 to 8760 hours, query only,
  [`NOW_AGO`](../../../src/sortyard/console/views.py#L76)); `refresh_seconds` is 5 to 86400
  ([L68](../../../src/sortyard/console/views.py#L68));
- every value a component shows is a field of the bound operation's 200 response schema
  ([`view_fields.unbound_values`](../../../src/sortyard/console/view_fields.py#L185)); this
  check reads `spec/` from the repository and runs in the tests, not in the service.

The installed API has no `spec/` directory, so the schemas and each operation's query parameters
are packaged as [`console/schemas.json`](../../../src/sortyard/console/schemas.json), rewritten by
`python -m sortyard.console.views` ([`build_bundle`](../../../src/sortyard/console/views.py#L103)).

### 2. The view reads

| Operation | Roles | Handler | Promise |
|---|---|---|---|
| [listViews](../../../spec/openapi.json#L21494) | admin operator viewer | [`list_views`](../../../src/sortyard/api/views.py#L45) | built-in views (`builtin: true`) then the workspace's stored views; a stored row with a built-in's id replaces it |
| [getView](../../../spec/openapi.json#L21569) | admin operator viewer | [`get_view`](../../../src/sortyard/api/views.py#L56) | the stored row, else the built-in, else 404; an audited read ([`PROTECTED_READS`](../../../src/sortyard/api/routing.py#L249)) |

A view holds no data, so a project-confined token reads every view. There is **no write
operation for views** in the served set or in `spec/openapi.json`; `console_view` and
`console_view_version` exist and nothing writes them. Built-in files are checked by the test
suite ([`builtin_errors`](../../../src/sortyard/console/views.py#L485)), not when served; a file
that cannot be read as a view is skipped and logged ([`builtin_views`](../../../src/sortyard/console/views.py#L471)).

### 3. The shipped views

Files in [`src/sortyard/console/views/`](../../../src/sortyard/console/views/board.json):

| View | Route | Reads (refresh seconds) |
|---|---|---|
| board | `/board/{project_id}` | `listItems` by `state_kind`, open kinds only (30): waiting on a person (`decision`, or any open kind owned by `person`), in work, waiting on something else, queued |
| overview | `/overview/{project_id}` | `getItemThroughput`, `listItemProjects`, `listItems` (30 to 60) |
| project | `/projects/{project_id}` | `listItems`, `listProjectAsks` (30): the "Open asks" table with item, title, state, question, answers, asked |
| chains | `/chains/{project_id}` | `listItems` (30) |
| pickup | `/pickup/{project_id}` | `getPickupPreview` (30) |
| requests | `/requests/{project_id}` | `listBacklog`, `listItems` (30) |
| runs | `/runs/{project_id}` | `listRuns` (30, 60) |
| delivery | `/delivery/{project_id}` | `getItemThroughput`, `listRuns` (30, 60) |
| throughput | `/throughput/{project_id}` | `getItemThroughput` (60) |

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
- **An open console keeps its person signed in:** once the startup check finds the cookie
  session, and every 30 minutes after, it calls `POST /v1/session/extend`; a failure shows
  nothing and is tried again at the next turn.
- **Calls** are same-origin `fetch`. Every call carries `X-Sortyard-Console`
  ([session.ts](../../../console/src/shell/session.ts#L94)), naming whose session the tab
  believes it holds.
- **The frame** ([`Shell`](../../../console/src/shell/Shell.tsx)), live since the console rework's
  first phase. One navigation, a rail on a desktop and a bar at the bottom of a phone: Home, Inbox,
  the classic views (on a phone, the entry Views opens a page that lists them) and
  Settings. The top bar has the breadcrumbs, the project picker and the Me menu (role, workspace,
  theme, Sign out; also Settings > Me). Dark is the default theme. A role the API refuses the
  console's reads (any but admin, operator and viewer) is offered Home and Settings > Me only, and
  the frame reads nothing for it ([`canRead`](../../../console/src/shell/session.ts)).
- **Home** ([`Home`](../../../console/src/home/Home.tsx), `/console/`), live since the rework's fourth
  change: a fixed screen that only reads, over all the projects the person may read, whatever the
  picker says. Its cards, in this order, each load and fail alone ("Could not read …" with Retry;
  what an earlier read answered stays, with its age). Running now and Merged read by project, so
  they, and Waiting on you, also need `listItemProjects`:
  - **Waiting on you:** how many asks have the person's role in `asked`, and the first three in the
    Inbox's order, each a link to its ask. Its links to the Inbox set the picker back to every
    project, so the Inbox shows what was counted. It is the frame's own read of the asks. A viewer is never
    asked: their card, "Waiting on a person", has every ask.
  - **Running now:** the five newest open stays in work (`listRuns`, `open=true`: state kind `work`,
    not owned by a person), each a link to its item. Only a project that `listItemProjects` counts
    work for is read, page by page until as many are found.
  - **Subscriptions:** only when one is not `valid` (or while that is not known: loading, or a failed
    read), naming it and its state. A person confined to one project always has the card, and it
    says only "Set by the workspace's admins."
  - **Merged, last 7 days:** one number per project (`getItemThroughput`, UTC days), for the ten with
    the most open items, each a link to the project's merges
    ([`MergedPage`](../../../console/src/home/MergedPage.tsx), `/console/v/-/home/merged/<project>`):
    the same read's number, day by day, and every item that ended since that window began
    (`listRuns`, `open=true`, `since`), with its state. The API does not say which names of an adopted
    table mean merged, so an item that ended in such a state is "Ended" there.
  - With no open ask and nothing in work, the first two cards are one line: "Nothing is running and
    nothing waits on you." A role the API refuses these reads is told so, and nothing is read.
  - Not there yet: the Setup checklist and the One owner card.
- **The Inbox** ([`Inbox`](../../../console/src/inbox/Inbox.tsx), `/console/inbox`), live since the
  rework's second change: the open asks of every project the person may read, the one that holds up
  most items first, then the oldest. A row has the item, its cause in words, how many items it
  holds, the time left before its default applies (`deadline`; an ask with none says that it waits)
  and the answers it takes. "Mine" (on at first, kept in the address as `?mine=no` when off) shows
  the asks whose `asked` has the person's role; a viewer has no such filter. The project picker
  narrows it to one project. The asks are read once for the frame
  ([`useAsks`](../../../console/src/inbox/asks.ts)), four projects at a time, so the count in the
  navigation and the list agree; the count shows only once every project has answered. A project is
  read when `listItemProjects` says that it has open asks (`asks`: an escalated item counts under
  `need`, not `decision`). A refresh and a Retry wait in the same queue of four.
- **An ask's page** ([`AskPage`](../../../console/src/inbox/AskPage.tsx), `/console/inbox/<item_id>`):
  the question, the cause, what stopped (state, run, time used of its limit), what matters for the
  cause as the stop recorded it (a link to the checks on GitHub, each finding still open with its
  kind and the fixer's answer, the last 20 lines of the log), the items
  it holds up, and a button for each answer it takes. An answer opens its field, and `restart` and
  `withdraw` ask for the item's id; sending is one `requestItemChange`, which names the
  stay the person saw (`stay_entered_at`): if the item has left it, the API answers 409 and nothing is
  sent. A changed spec sends the new outcome alone; the API keeps the rest as stored. The page then shows it sent,
  delivered and picked up (`listItemRequests`). It reads `getItem`, `listItemRuns` and
  `listItemRequests` with each turn of the frame, and every 3 seconds after sending until the work
  is picked up (10 minutes at most). A person whose role is not in `asked` sees all of it, no
  buttons, and who can answer: so an admin has buttons only once the ask has waited two hours. Until
  `listProjectAsks` has said who is asked for this very stay there are no buttons, but a Retry. An
  ask with no answers of its own (a withdrawn blocker) says that it is answered through the API.
- **Drafts** ([`drafts.ts`](../../../console/src/inbox/drafts.ts)): what a person typed for an ask
  stays in its tab (`sessionStorage`, never `localStorage`) until it is sent, so a reload keeps it and
  no other tab reads it. **A draft does not outlast its tab**: closing the tab loses it. The store names
  whose it is and the session that may use it, a random id made each time a session is known. The
  texts stay only for the same person in the same workspace: the authenticated actor of `getSession`, or for a
  break-glass session its token (`token_id`), as the tokens of one role binding share their actor and
  the name one was issued for is only typed. For anybody else the store is emptied. Signing out takes
  the texts off the page at once and empties the store when the session is over; until the API confirms
  that, and when a session expired, they wait for the same person in that tab. Drafts the version
  before left in `localStorage` are taken into the tab of the same person once their session is known,
  and removed there only after that write; anybody else's are removed. When the browser does not take
  a write, the text stays in the console and the page says that a reload would lose it. Every write names the session it began
  in and does nothing once the store has another or none, so an answer that arrives late puts nothing
  back, and a page whose session ended shows no text any more.
  When the item moved on meanwhile the page says so, and what was typed can still be copied.
- **The Item screen** ([`ItemPage`](../../../console/src/items/ItemPage.tsx)), live: a fixed screen at
  `/console/items/<id>`, whatever a saved view's route is. It only reads: `getItem`, `listItemRuns`
  and, per tab, `getItemTimeline` or `getItemLog`.
  - Its header says the state in words, who acts, the time left to the current run's deadline, the
    project, lane and repository, the pull request of the newest run that has one, and the items it is
    blocked by and blocks. An item that waits on a person (escalated, model capacity an operator was told
    of, or ended with Jobs that could not be cleaned up) says why, with a link (Answer; for a role that
    may not answer, See the question) to its question. A role that may not answer is told that it only reads.
  - **Its question** (`/console/items/<id>/ask`) says what the item asks and the answers it takes, from
    `getItem`. It sends no answer itself: it leads to the ask's page under the Inbox. An item
    that waits only because a blocker was withdrawn is not marked here: `getItem` does not say so.
  - **Timeline** groups the item's events by run (the stays of one dispatch; a request that interrupted a
    run, and the decision that resumed it, are in that run), in words, and names the pinned workflow
    version once.
  - **Log** (`/console/items/<id>/log`, `?job=<dispatch>` for one Job; without it the newest, which
    the address then names) shows the kept log of one Job, of any stage that runs one, with find, wrap,
    copy and Jump to end. It follows a log until the log itself has ended, also after its run was
    left (the lines of a spec, design, draft or delivery review Job are kept only once it has ended);
    scrolling up stops that and Jump to end resumes it. A lost connection is tried again, later each time. A log that
    is incomplete, cut at the storage cap, or still missing its last lines says so.
  - Findings, eval runs and decisions are still classic views, linked above the screen.
- **Banners** ([`Banners`](../../../console/src/shell/Banners.tsx)): a break-glass session (its role
  and the person it is for, `on_behalf_of` of `getSession`), a session within 15 minutes of its
  end, a drained workspace (`getDrain`), and a subscription that expired or could not be refreshed
  (`listSubscriptions`).
- **The frame's reads** ([`frame-reads.ts`](../../../console/src/shell/frame-reads.ts)) run again
  when `streamEvents` says something changed (at most every 10 seconds) and every minute, while the
  page is visible. A read under way settles before it is made again. A failed read leaves its element out; a lost stream is opened again, and the
  minute's refresh does without it.
- **Classic views** are those of `listViews`. A view's entry fills `{project_id}` from the project
  picker, which is filled by `listItemProjects`; with no project picked, the entry opens the view's
  title, "Choose a project to see this." and a button per project (`ChooseProject`). A view whose
  route needs any other parameter asks for it on its page (`GiveParams`). Views of an item (its id,
  and at most its project) are not in the list: they are linked above the open item's page. This
  settles the "Not verified" on [component 11](../components/11-user-interface.md).
- **Routes** ([`routes.ts`](../../../console/src/shell/routes.ts)): a fixed screen's own address is
  under `/console/v/-/` (`home`, `home/merged/<project>`, `views`, `settings/<page>`), which no saved view can take
  (no view's id is `-`), `/console/items/<id>` and its `/log` are the Item screen's, `/console/inbox`
  and `/console/inbox/<item_id>` are the Inbox's, `/console/` is Home's, and
  `/console/v/<view_id>/<params…>` names a view outright. Any other path is matched against
  view routes, a literal segment beating a parameter
  ([`viewTarget`](../../../console/src/views/runtime.ts#L112)), and then against the fixed screens:
  `/console/views`, `/console/settings/<page>` and the same screens
  under `/console/-/` (their own address before) open them unless a
  saved view's route takes the path. The address alone decides what opens. The addresses from before
  the frame still open (`#/overview`, `#/settings`, `#/items/<id>`, `/console/decisions`).
  `#/notify/<id>` asks the person to confirm the address before it redeems the link. An address that
  names nothing gets a screen without the frame
  ([`NotFound`](../../../console/src/shell/NotFound.tsx)): "There is no page at this address." with
  links to Home and to the last page visited, its query included. A role that may not list the saved
  views is told that its role does not open the page at the address of a view Sortyard ships
  (`console/src/views/builtin-routes.json`, written by `console/scripts/operations.py`), and at any
  other unknown address that, if it is a saved view, its role does not open it.
- **Words** ([`words.ts`](../../../console/src/words.ts)): the console's words for times, item
  states, ask causes, answers and timeline events. The Inbox, an ask's page and the Item screen use
  them; the classic views do not.
- **The view page** ([`ViewPage`](../../../console/src/views/ViewPage.tsx#L24)) calls `getView`,
  checks the spec again on the client against the catalog the renderer uses
  ([`viewErrors`](../../../console/src/views/runtime.ts#L30)), renders, then reads each binding
  ([`bindingUrl`](../../../console/src/views/runtime.ts#L156)) through all pages up to 20
  ([`MAX_PAGES`](../../../console/src/views/runtime.ts#L189)), again every `refresh_seconds`
  (minimum 5, [`refreshMs`](../../../console/src/views/runtime.ts#L265)). A failed binding shows
  its error in place; the others render. It only ever calls `apiGet`.
- **Settings** ([`Settings.tsx`](../../../console/src/settings/Settings.tsx)), each page at its own
  address: Providers, Subscriptions, API keys, Workflows, Notifications, Access, Me, and Usage (read only: whether each model account has room,
  and what each project used, from `listCredentials` and `getUsage`). With an ask's answer, these are the console's only writes (`apiSend`:
  provider config, credentials, subscription sign-in, definition check and adopt, notification
  addresses and choices, members and tokens). A person confined to one project is not offered
  Providers, Subscriptions and API keys, whose addresses still open read-only. Notifications is offered
  only to a person's cookie session: the API refuses its reads to a token.
- **Settings > Subscriptions** ([`Subscriptions.tsx`](../../../console/src/settings/Subscriptions.tsx)),
  live since the console rework. Per provider (Claude Code, Codex), each named sign-in: whether it
  works in words, and why not; who it is signed in as (Claude's `setup-token` does not say which
  account, so the page asks for it with the code and shows it as entered, not confirmed by Claude); its last success, expiry and capacity; and Sign in again and
  Remove. "Add a sign-in" starts one under a new name. A sign-in under way shows
  its step in words, who started it, and the time it has left. One that failed or ran out says why
  and offers Start again, also when the page is opened again in the same tab within the hour the API
  keeps it. A submitted code or a cancel that got no answer is said to be not known, and the next
  poll settles it. A credential store that does not answer: "The credential store is not answering. Nothing
  was changed." The controls are for whoever `listSubscriptions` lists the pending sign-ins to
  (`pending_sign_ins`), which an owner or admin gets and a member or viewer does not; those read
  states only, as does a person confined to one project. It calls `listSubscriptions`, the Claude and
  Codex sign-in operations and `removeCredential`, and no other.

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

No code in Sortyard writes these tables; the read handlers still serve any stored rows ([`api/views.py`](../../../src/sortyard/api/views.py#L45)). Built-in views are package files, not rows. **Not verified:** whether any deployment holds rows in them.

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

The server check is meant to run before a view is stored
([0007 comment](../../../charts/sortyard/migrations/0007_console_views.sql#L4)); with no write
operation it runs only in the tests. The client check runs on every view the console opens.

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
  Settings. They answer asks in the Inbox; they admit work through the API or the CLIs, not the
  console.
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
| Not signed in, or session expired | 401 on `GET /v1/session` | sign-in screen; "You were signed out. Sign in and you will be back where you were." after expiry; the sign-in returns to the page that was open | no |
| API or database unreachable | network error, timeout or 5xx | "Sortyard is not answering." with Retry and Sign out; the token is kept | no |
| Cookie changed to another person's session | 401 `session_changed` | signs out | no |
| `listViews` fails | its status | the fixed screens stay; "Views could not be listed.", tried again every minute | no |
| A count or banner read fails | its status | that element is left out, and read again quietly | no |
| Address unknown | none | "There is no page at this address." with links to Home and the last page | no |
| View id unknown | 404 on `getView` | "No view <id>." | no |
| View spec breaks the client catalog | 200 | "This view cannot be shown: it breaks the console's catalog." with each error | no |
| One binding fails (403 role, 404, 5xx) | that read's problem | the error in place of that binding's data; the rest render | no |
| One project's asks cannot be read | its status | the Inbox says "Could not read asks for <project>." with Retry; the other projects' asks show; no count | no |
| A later read of the asks or an item fails | its status | what was read stays, with "Could not refresh.", when it was read, and Retry | no |
| An answer is refused | 409, 422 or 403 | "The item moved on while you were answering.", each reason, or who can answer; the draft stays | no |
| A list not yet answered | no whole answer to its binding, and no row yet | "Loading…" in place of its empty text; the first read then shows its rows page by page | no |
| A list longer than 20 pages | `next_cursor` still set | a "Load more (the next 20 pages)" control | no |
| No project picked, or the project has no items | `listItemProjects` lacks it | a project view asks for one, with a button for each project listed | no |
| Stored view row that breaks the rules | served as stored (no server check at read) | refused by the client check | no |
| Item id unknown, or in a project the caller may not open | 404, or 403 `project_scope`, on `getItem` | "No item <id>.", or "This item is in a project you cannot open." | no |
| A read of an item fails after it was shown | its status | what was read stays, with the time it is from, and is read again | no |

## Built vs designed

**Built:** the console shell, sign-in screen, Home, the Inbox and an ask's page, settings pages, nine views, the catalog, both view
checks, `listViews` and `getView`, single-page serving.

**Designed only:**

- **SORTYARD-338** `sy-user-views` (Backlog): views as versioned definitions in the registry,
  each built-in the default version; fork and customize; every shown field checked against the
  API schema (today's test-only field check made part of the write); the concierge drafts views.
  No view write operation exists in the spec yet.
- **SORTYARD-339** `sy-concierge` (Backlog) and **SORTYARD-302** `sy-concierge-routine-stops`
  (Backlog), above. Depends on SORTYARD-307 (Backlog) and, for channels, SORTYARD-335 (Backlog).
- **SORTYARD-340** `sy-asks-inbox` (Backlog): typed asks and their renderers
  ([08](08-task-tracker.md#built-vs-designed)). The Inbox, drafts and visible delivery are live, for
  the one shape an ask has today. Saved filters are not built.
- **SORTYARD-313** `sy-console-usage` (Backlog), **SORTYARD-329** `sy-console-notify-settings`
  (Backlog).
- The Item screen's further tabs (runs, changes, findings, spec), an audit view, and any console
  write for items (but an ask's answer) or backlog are not built
  and not on the board as separate entries (**Not verified** beyond the listing in the board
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
