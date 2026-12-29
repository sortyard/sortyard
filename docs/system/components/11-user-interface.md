# 11. User interface

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** partial; the concierge is not
built.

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
  | board | `/board/{project_id}` | `listItems` |
  | overview | `/overview/{project_id}` | `getItemThroughput`, `listItemProjects`, `listItems` |
  | project | `/projects/{project_id}` | `listItems`, `listProjectAsks` |
  | chains | `/chains/{project_id}` | `listItems` |
  | pickup | `/pickup/{project_id}` | `getPickupPreview` |
  | requests | `/requests/{project_id}` | `listBacklog`, `listItems` |
  | runs | `/runs/{project_id}` | `listRuns` |
  | delivery | `/delivery/{project_id}` | `getItemThroughput`, `listRuns` |
  | throughput | `/throughput/{project_id}` | `getItemThroughput` |

- **View API:** `listViews`, `getView`. A stored view with a built-in's id replaces it. There is
  no write operation for views; the tables `console_view` and `console_view_version` exist but
  nothing writes them.
- **Home** (hand-built, reads only): what waits on the person, what runs, the subscriptions that are
  not valid and what was merged in the last 7 days
  ([15](../subsystems/15-console-concierge-views.md)).
- **Settings pages** (hand-built, never generated): Providers, Subscriptions (sign-in), API
  keys (write-only, admin), Workflows (read, check, adopt definitions), Usage (read only)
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

Built: the console with built-in views, settings and sign-in. Not built:

- **the concierge** (no code at all; SY-DEC-036 places it outside the runtime as an ordinary API
  client with a role). Designs: routine stops by rule
  ([`concierge-routine-stops.md`](../../decisions/concierge-routine-stops.md), SORTYARD-302) and
  the concierge on every surface (SORTYARD-339);
- **typed asks** (each with its own renderer and pinned material; SORTYARD-340). The console's
  Inbox is live ([15](../subsystems/15-console-concierge-views.md)): `listProjectAsks` lists what a
  person must answer in one shape, and an ask's page keeps the draft, sends the answer and shows it
  delivered and picked up. A workflow question (an escalation) is answered with
  `requestItemChange`; a `blocker-withdrawn` entry has no question or answer verbs and is
  cleared by relinking (`amendItem`) or admitting a replacement;
- **user-defined views** (fork a built-in, build a dashboard; SORTYARD-338);
- usage and budget views (SORTYARD-313) and notification settings (SORTYARD-329);
- the vision notes the console's design waits on requirements (owner intent I115).
- **Not verified:** how navigation fills a view's `{project_id}`.

## Doctrine

R7: findings reach the console only through redacted reads. R1/R3: API keys are write-only in
the UI.

## Decisions and board

- SY-DEC-023, SY-DEC-028, SY-DEC-030, SY-DEC-033, SY-DEC-036, SY-DEC-042 (destructive actions
  only in the console).
- Board: SORTYARD-338, SORTYARD-339, SORTYARD-340, SORTYARD-302, SORTYARD-313, SORTYARD-329.
