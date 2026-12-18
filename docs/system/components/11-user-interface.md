# 11. User interface

**Checked against:** sortyard `37b8da53` (main, 2026-12-18). **State:** partial; the concierge is
not built, and views cannot yet be edited from the console.

## What it owns

The console (a React app served by the API process) and, in the vision, the concierge. Both act
only through the API: the console has no back door to the database.

## Surface

- **Stack:** React 19, A2UI (`@a2ui/react`) rendering, shadcn/ui-style components in
  [`console/src/components/ui`](../../../console/src/components/ui) (SY-DEC-023). The bundle is built in the image and in CI, not
  committed (SY-DEC-030); the API serves it with a single-page fallback.
- **Built-in views** ([`src/sortyard/console/views`](../../../src/sortyard/console/views)), each a route plus A2UI messages plus
  bindings to GET operations:

  | View | Route | Reads |
  |---|---|---|
  | board | `/board` | `listItemProjects` |
  | overview | `/overview/{project_id}` | `getItemThroughput`, `listItemProjects`, `listItems` |
  | project | `/projects/{project_id}` | `listItems`, `listProjectAsks` |
  | chains | `/chains/{project_id}` | `listItems` |
  | pickup | `/pickup/{project_id}` | `getPickupPreview` |
  | requests | `/requests/{project_id}` | `listBacklog`, `listItems` |
  | runs | `/runs/{project_id}` | `listRuns` |
  | delivery | `/delivery/{project_id}` | `getItemThroughput`, `listRuns` |
  | throughput | `/throughput/{project_id}` | `getItemThroughput` |
  | item | `/items/{item_id}` | `getItem`, `listItemRuns`, `getItemFindings`, `listEvalRuns` |
  | evals | `/evals` | `listEvalRuns` |
  | decisions | `/decisions` | `listDecisions` |
  | project-decisions | `/projects/{project_id}/decisions` | `listDecisions` |
  | item-decisions | `/items/{item_id}/decisions` | `listDecisions` |

  The `item` detail view and the `item-decisions` DecisionLog view are reachable for the item open
  now: the shell fills `{item_id}` from the current item, so they get a navigation entry when an
  item is open. A `#/items/<id>` link opens the `item` view when its route takes it.

- **View API:** `listViews`, `getView`, and `saveView` (admin or operator, writes `console_view`
  and a `console_view_version` after the server checks the spec). A stored view with a built-in's
  id replaces it. A separate view-request API (`createViewRequest`, `listViewRequests`,
  `getViewRequest`) files a request for a view in words; the kernel's view agent answers it against
  the `saveView` check, and a person turns an answer into a view with `saveView`. The console does
  not call `saveView` or the request writes yet, so views are still read-only in the UI.
- **Settings pages** (hand-built, never generated): Providers, Subscriptions (sign-in), API
  keys (write-only, admin), Workflows (read, check, adopt definitions), Notifications (bind a
  channel address and choose channels per event kind), Access (members with their roles, role
  bindings and their tokens, issue a break-glass operator or service-account token shown once)
  ([`console/src/settings`](../../../console/src/settings)).

## How it works today

- **View checks** ([`console/views.py`](../../../src/sortyard/console/views.py), [`console/view_fields.py`](../../../src/sortyard/console/view_fields.py)): a view's A2UI messages
  are validated against the vendored A2UI v1.0 schema and Sortyard's component catalog; only
  `createSurface` and `updateComponents` are allowed; each binding must be a GET a viewer may
  call with exact parameters; every value shown must be a field of the bound response schema.
  The tests run this on every built-in view. Admission's feasibility check reads the same
  catalog.
- **Sign-in:** the browser signs in through an OIDC provider at `/v1/auth/*`, with a second
  factor required ([13](13-policy-and-identity.md)). The session is an HttpOnly, Secure,
  SameSite=Strict cookie, checked on every request; writes must carry the console header. A
  break-glass bearer token can be pasted and is kept in session storage only.
- **Calls** are same-origin `fetch`; a 401 clears a pasted token.

## Built versus vision

Built: the console with built-in views, six settings pages (including Notifications and Access)
and sign-in; `saveView` and the view-request API server-side. Not built:

- **the concierge** (no code at all; SY-DEC-036 places it outside the runtime as an ordinary API
  client with a role). Designs: routine stops by rule
  ([`concierge-routine-stops.md`](../../decisions/concierge-routine-stops.md), SORTYARD-302) and
  the concierge on every surface (SORTYARD-339);
- **the asks inbox** (typed asks with their own renderers, draft-and-send answers, pinned
  material, delivered and picked-up receipts; SORTYARD-340). Today `listProjectAsks` lists
  what a person must answer in one shape. A workflow question (an escalation) is answered with
  `requestItemChange`; a `blocker-withdrawn` entry has no question or answer verbs and is
  cleared by relinking (`amendItem`) or admitting a replacement;
- **editing views in the console** (fork a built-in, build a dashboard; SORTYARD-338). The server
  side is built (`saveView`, the view-request API); the console does not call it yet;
- usage and budget views (SORTYARD-313);
- the vision notes the console's design waits on requirements (owner intent I115).
- The shell fills a view's `{project_id}` from the project picker and `{item_id}` from the item
  open now ([`Shell.tsx`](../../../console/src/shell/Shell.tsx#L194)); a view whose route needs any
  other parameter gets no navigation entry.

## Doctrine

R7: findings reach the console only through redacted reads. R1/R3: API keys are write-only in
the UI.

## Decisions and board

- SY-DEC-023, SY-DEC-028, SY-DEC-030, SY-DEC-033, SY-DEC-036, SY-DEC-042 (destructive actions
  only in the console).
- Board: SORTYARD-338, SORTYARD-339, SORTYARD-340, SORTYARD-302, SORTYARD-313. SORTYARD-329
  (notification settings) is built, see [07](../subsystems/07-notifications-and-connectors.md).
