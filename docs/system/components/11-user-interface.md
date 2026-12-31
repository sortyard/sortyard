# 11. User interface

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** partial; the concierge is not
built.

## What it owns

The console (a React app served by the API process) and, in the vision, the concierge. Both act
only through the API: the console has no back door to the database.

## Surface

- **Stack:** React 19, shadcn/ui-style components in
  [`console/src/components/ui`](../../../console/src/components/ui) (SY-DEC-023). The bundle is built in the image and in CI, not
  committed (SY-DEC-030); the API serves it with a single-page fallback.
- **Home** (hand-built, reads only): what waits on the person, what runs, the subscriptions that are
  not valid and what was merged in the last 7 days
  ([15](../subsystems/15-console-concierge-views.md)).
- **Inbox, Board and the item's page** (hand-built): the open asks, the open items of every project
  or the one picked, and one item ([15](../subsystems/15-console-concierge-views.md)). The menu is
  Home, Inbox, Board and Settings.
- **Settings pages** (hand-built, never generated): Providers, Subscriptions (sign-in), API
  keys (write-only, admin), Workflows (read, check, adopt definitions), Usage (read only)
  ([`console/src/settings`](../../../console/src/settings)).

## How it works today

- **Sign-in:** the browser signs in through an OIDC provider at `/v1/auth/*`, with a second
  factor required ([13](13-policy-and-identity.md)). The session is an HttpOnly, Secure,
  SameSite=Strict cookie, checked on every request; writes must carry the console header. A
  break-glass bearer token can be pasted and is kept in session storage only.
- **Calls** are same-origin `fetch`; a 401 clears a pasted token.

## Built versus vision

Built: the console's screens, settings and sign-in. Not built:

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
- usage and budget views (SORTYARD-313) and notification settings (SORTYARD-329);
- the vision notes the console's design waits on requirements (owner intent I115).

## Doctrine

R7: findings reach the console only through redacted reads. R1/R3: API keys are write-only in
the UI.

## Decisions and board

- SY-DEC-023, SY-DEC-028, SY-DEC-030, SY-DEC-033, SY-DEC-036, SY-DEC-042 (destructive actions
  only in the console).
- Board: SORTYARD-339, SORTYARD-340, SORTYARD-302, SORTYARD-313, SORTYARD-329.
