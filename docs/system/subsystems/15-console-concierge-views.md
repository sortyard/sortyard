# Console, concierge and views

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [11. User interface](../components/11-user-interface.md)
**State:** partial. The console is built; it reads only, except on the settings pages and an ask's page, where a person answers. The concierge (SORTYARD-302, SORTYARD-339) is designed only. The classic views and their engine were taken out on 2026-12-31 (sy-out-classic-views; SY-DEC-023, amended).

The console is a React single-page app the API process serves under `/console/`: a few screens,
each made by hand for its purpose. The menu is Home, Inbox, Board and Settings; an item and an ask
have pages of their own. Only an ask's page and the settings pages write.
The **concierge** is the vision's agent that answers people
and routine stops on every surface, only through the API; there is no code for it. See
[concepts: concierge](../concepts.md#platform-vocabulary).

## Boundary

**Inside:** the console bundle and its shell (sign-in screen, navigation, project picker,
routes); its screens; serving the bundle; the design for the concierge.

**Outside:**

| Thing | Owner |
|---|---|
| Sign-in, the session cookie, the CSRF header check, roles | [09 Identity, policy and audit](09-identity-policy-audit.md) |
| Items, backlog, asks and their reads; what an answer does to the item | [08 Task tracker](08-task-tracker.md) |
| Runs, throughput, findings and logs the screens show | [04 Job orchestrator](04-job-orchestrator.md), [10 Evidence and doctrine](10-evidence-and-doctrine.md) |
| Provider configuration, API keys, subscription sign-in (settings pages) | [01 Model-provider gateway](01-model-provider-gateway.md), [02 Credential manager](02-credential-manager.md) |
| Workflow definitions (Workflows settings page) | [12 Definitions registry](12-definitions-registry.md) |
| Channels the concierge would speak on (Slack, email, chat) | [07 Notifications and connectors](07-notifications-and-connectors.md) (designed) |
| Usage and budget numbers for a console page | [11 Budget and capacity](11-budget-and-capacity.md) (designed) |
| Building the bundle into the image | [14 Infrastructure integrations](14-infrastructure-integrations.md) (Dockerfile and CI, SY-DEC-030) |

## Abstractions it provides

### 1. The console shell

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
  Board and Settings. The top bar has the breadcrumbs, the project picker and the Me menu (role, workspace,
  theme, Sign out; also Settings > Me). Dark is the default theme. A role the API refuses the
  console's reads (any but admin, operator and viewer) is offered Home and Settings > Me only, and
  the frame reads nothing for it ([`canRead`](../../../console/src/shell/session.ts)).
- **Home** ([`Home`](../../../console/src/home/Home.tsx), `/console/`), live since the rework's fourth
  change: a fixed screen that only reads, over all the projects the person may read, whatever the
  picker says, but for the project `canary`: it shows only when it is picked, and is gone as soon as it is not. It has four parts, in
  this order, each loading and failing alone ("Could not read …" with Retry; what an earlier read
  answered stays, with its age). All need `listItemProjects`, and a project it counts nothing for is
  not read:
  - **Waiting on you:** how many asks have the person's role in `asked`, and the first three in the
    Inbox's order, each a link to its ask. Its links to the Inbox say every project in
    their address (`project=`, empty), which sets the picker back, also when the address is opened directly.
    The Inbox and its count in the navigation have the canary's asks too. It is the frame's own read of the
    asks. A viewer is never asked: their card, "Waiting on a person", has every ask.
  - **Running now:** the five newest open stays in work (`listRuns`, `open=true`: state kind `work`,
    not owned by a person), each a link to its item, with how long its step has gone on and how long
    the item has in all (since its first stay, `listItemRuns`).
  - **Next:** the first five of the queue (`getProjectQueue`: what the scheduler owns, or has no state
    yet), by title and project, each project's in the order its queue has them. Between projects, the
    first that waits on no open item goes first, then the one longest there. The
    scheduler also puts an urgent item, and one that others wait on, before the rest: that order is
    in no read. Backlog entries not yet admitted are not in it.
  - **Merged:** the last ten merges, however long ago, by title, project and when, each with a link
    to its item and one to its pull request (`getItemThroughput` says which items merged in the last 90
    days and `getItemTimeline` whether one that ended before them did, `listRuns` when, `getItem` the
    pull request). The number of the last 7 UTC days (with none, "See all that was merged") leads to
    [`MergedPage`](../../../console/src/home/MergedPage.tsx) (`/console/v/-/home/merged`; one
    project's is at `home/merged/<project>`): that number day by day, and every item that ended in
    those days: "Merged" for one the number counts and "Ended without a merge" for any other,
    whatever its table names that state. An item that ended after the number was computed is not listed.
    Below them are the merges before those days, ten at a time ("Show older").
  - A role the API refuses these reads is told so, and nothing is read. A subscription that stopped
    working is in the frame's banner, not on Home.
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
  `listProjectAsks` has said who is asked for this very stay there are no buttons, but a Retry. When a later
  read of it fails, the question stays and the person may type, but nothing can be sent until a read succeeds. A
  project that `listItemProjects` reports with no ask is never read: Retry reads that report again. An
  ask with no answers of its own (a withdrawn blocker) says that it is answered through the API. An
  item closed with its fix rounds spent has one button, Start over, beside the outcome the new item
  starts from; pressing it opens the new item.
- **Drafts** ([`drafts.ts`](../../../console/src/inbox/drafts.ts)): what a person typed for an ask
  stays in the browser (`localStorage`) until it is sent, and is removed when another person signs in: another
  authenticated actor of `getSession`, or for a break-glass session another token (`token_id`), as
  the tokens of one role binding share their actor and the name one was issued for is only typed. When the item moved on meanwhile the page says so, and what was typed can still be copied. If it asks
  again, that text stands where the form would be, and the form opens, empty, once it is discarded.
- **The Board** ([`Board`](../../../console/src/board/Board.tsx), `/console/board`): the open items
  of every project the person may read, or of the one the project picker names, in four columns:
  waiting on a person (`decision`, or any open kind owned by `person`), in work, waiting on
  something else, queued. Each card leads to its item. It reads `listItems` by `state_kind` for each
  project that `listItemProjects` counts open items in. When some of those lists fail, the cards of the
  others stay beside the error, and a failed list keeps what it answered before.
- **The Item screen** ([`ItemPage`](../../../console/src/items/ItemPage.tsx)), live, at
  `/console/items/<id>`. It only reads: `getItem`, `listItemRuns`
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
- **Banners** ([`Banners`](../../../console/src/shell/Banners.tsx)): a break-glass session (its role
  and the person it is for, `on_behalf_of` of `getSession`), a session within 15 minutes of its
  end, and a subscription that expired or could not be refreshed
  (`listSubscriptions`).
- **The frame's reads** ([`frame-reads.ts`](../../../console/src/shell/frame-reads.ts)) run again
  when `streamEvents` says something changed (at most every 10 seconds) and every minute, while the
  page is visible. A read under way settles before it is made again. A failed read leaves its element out; a lost stream is opened again, and the
  minute's refresh does without it.
- **Routes** ([`routes.ts`](../../../console/src/shell/routes.ts)): `/console/` is Home's,
  `/console/inbox` and `/console/inbox/<item_id>` the Inbox's, `/console/board` the Board's,
  `/console/items/<id>` and its `/log` the Item screen's, and `/console/v/-/` has the others (`home`,
  `home/merged`, `home/merged/<project>`, `settings/<page>`). The address of a classic view, by its route
  (`/console/board/<project>` too) or as `/console/v/<view_id>/…`, opens Home. The
  addresses from before the frame still open (`#/settings`, `#/items/<id>`).
  `#/notify/<id>` asks the person to confirm the address before it redeems the link. An address that
  names nothing gets a screen without the frame
  ([`NotFound`](../../../console/src/shell/NotFound.tsx)): "There is no page at this address." with
  links to Home and to the last page visited, its query included.
- **Words** ([`words.ts`](../../../console/src/words.ts)): the console's words for times, item
  states, ask causes, answers and timeline events. 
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

### 2. Serving

[`console_file`](../../../src/sortyard/services/api.py#L192) maps `/console/<path>` to a file
under the bundle, refusing traversal, and answers `index.html` for any path that names no file
(the single-page fallback). An install with no bundle says `console_not_built`
([`_console`](../../../src/sortyard/services/api.py#L368)).

## Abstractions it depends on

| Contract | Provider today |
|---|---|
| A session cookie, the console header check, and a role per caller | [09](09-identity-policy-audit.md): `/v1/auth/*`, [`routing._authorized`](../../../src/sortyard/api/routing.py#L153) |
| GET operations with stable 200 response schemas, paged by `next_cursor` | the API ([`spec/openapi.json`](../../../spec/openapi.json)); data from [08](08-task-tracker.md), [04](04-job-orchestrator.md), [10](10-evidence-and-doctrine.md) |
| A built bundle in the image | the Dockerfile's console stage and CI (SY-DEC-030), [14](14-infrastructure-integrations.md) |

## Mechanics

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
  every screen, aware of the run, item or selection on screen; in channels for notices and one-tap answers. It acts only through the API, under its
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
an acting identity under a person's session ([`act_as`](../../../src/sortyard/api/auth.py#L725)),
which takes the person's role narrowed by the identity's rights. Which one the concierge uses is
open (SORTYARD-307).

## Intended use

- **The owner and leads** watch Home, the Inbox and the Board; they set providers, credentials, subscriptions and workflow definitions in
  Settings. They answer asks in the Inbox; they admit work through the API or the CLIs, not the
  console.
- **Viewers** read every screen a viewer's role allows.
- **Operators on break-glass** paste a token when sign-in is not configured.
- **Designed:** the concierge answers routine stops.

## Doctrine it carries

- [R7. Reviewer text stays with its item](../doctrine.md#r7-reviewer-text-stays-with-its-item):
  findings reach the console only through redacted reads.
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
| A count or banner read fails | its status | that element is left out, and read again quietly | no |
| Address unknown | none | "There is no page at this address." with links to Home and the last page | no |
| One project's asks cannot be read | its status | the Inbox says "Could not read asks for <project>." with Retry; the other projects' asks show; no count | no |
| A later read of the asks or an item fails | its status | what was read stays, with "Could not refresh.", when it was read, and Retry | no |
| An answer is refused | 409, 422 or 403 | "The item moved on while you were answering.", each reason, or who can answer; the draft stays | no |
| Item id unknown, or in a project the caller may not open | 404, or 403 `project_scope`, on `getItem` | "No item <id>.", or "This item is in a project you cannot open." | no |
| A read of an item fails after it was shown | its status | what was read stays, with the time it is from, and is read again | no |

## Built vs designed

**Built:** the console shell, sign-in screen, Home, the Inbox and an ask's page, the Board, the Item
screen, settings pages, single-page serving.

**Designed only:**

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

The console is a client of the API and of nothing else: it needs an authenticated, same-origin API
with a session cookie and a CSRF header rule. The concierge would be a separate client of the same
API: it needs an identity it may act under, the person-answer operation, and for channels a
connector registry; it does not need the console's code.
