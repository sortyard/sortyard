# 13. Policy and identity

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** partial.

## What it owns

Who may do what, and on whose behalf: principals, workspace membership, acting identities,
sessions and sign-in adapters, API tokens, rights checks, two-party attribution, and the
decision policies that say who may answer which stop.

## Surface

- **Tables:** `principal` (`human` or `system`), `workspace_member`, `acting_identity`,
  `workspace_invite`, `principal_session`, `browser_sign_in`, `owner_claim`, `role_binding`,
  `api_token`, `policy` (and the prioritization and sequencing policies), `item_pin`.
- **Served operations:** `getSession`, `renewSession`, `createRoleBinding`,
  `issueServiceAccountToken`, policy reads, `createPolicy`, `proposePolicyVersion`. Members,
  invites and acting identities have store functions in [`principals.py`](../../../src/sortyard/principals.py) but **no served
  API**.
- **Two role systems:**
  - API (§7) roles on tokens: `admin`, `operator`, `viewer`, `filer` (human) and `conductor`,
    `build-worker`, `sensor`, `grooming-agent` (agent) ([`api/permissions.py`](../../../src/sortyard/api/permissions.py)). Create and
    claim may never be held together (also a database constraint).
  - Workspace roles `owner`, `admin`, `member`, `viewer` with rights such as `member.invite`,
    `credential.shared.write`, `stage.start` ([`principals.py`](../../../src/sortyard/principals.py) `ROLE_RIGHTS`, checked by one
    function, `can()`). A session maps owner and admin to API `admin`, member to `operator`,
    viewer to `viewer`.
- **Sign-in adapters** are plugins (entry point group `sortyard.auth_providers`: `oidc`,
  `token`).

## How it works today

- **A second factor is required.** An adapter that cannot assert one is refused; an assertion
  without one is refused unless the deployer's evidence rule waives it (I114). Per-issuer rules
  for Entra, Google and WorkOS are in [`auth/evidence.py`](../../../src/sortyard/auth/evidence.py) (this file is sign-in evidence, not
  R2 credential-use evidence).
- **Sessions** are `sys_` tokens stored hashed, checked on every request. A session ends 24
  hours after a console window was last open: it lasts 24 hours from sign-in, and an open console
  extends it at its start and every 30 minutes (`POST /v1/session/extend`; the second-factor time
  is unchanged). Sign-out, removal of the member and revocation still end it at once.
- **API tokens** are `sy_` tokens stored hashed. A build-worker token is confined to one stage
  run, a sensor token to one project. A filer token renews itself without revoking the old one
  (SY-DEC-035).
- **Operator tokens are break-glass** (#337): issued only `--on-behalf-of` a named human,
  marked `break_glass`, attributed to that human. Older operator tokens are attributed to
  `legacy_operator`.
- **Two-party attribution** ([`api/auth.py`](../../../src/sortyard/api/auth.py), [`api/store.py`](../../../src/sortyard/api/store.py)): every write names an actor and
  an on-behalf-of: the person (session), the person behind an acting identity, the named human
  (operator token), or the reserved `system` principal (service accounts). A worker's credential
  use is attributed to the run's bound principal.
- **Access policy is code:** the operation's roles, `can()`, and scope checks in handlers.
  **Decision policy is data:** [`kernel/decision_policy.toml`](../../../src/sortyard/kernel/decision_policy.toml), versioned and pinned per item
  ([5](05-workflow-system.md)). The §3.6 `policy` objects can be created but **no reader of them
  was found**; treat them as stored, not enforced.

## Built versus vision

Built: decision policies, roles, two-party audit, break-glass operator tokens, first-owner
bootstrap (merged, not installed). Not built:

- **no machine principal:** automation acts as `system` or through operator tokens on behalf of
  a human (SORTYARD-307 `sy-automation-principal`; whether a separate machine principal is still
  wanted after #337 is an owner decision);
- **standing start authorization and run-binding enforcement:** PR #339, built and deliberately
  not merged until SORTYARD-307 lands and a live R2 proof is seen (SORTYARD-318);
- **session cutover** for people (human operator tokens are still accepted; SORTYARD-319);
- members, invites and acting identities over the API;
- doctrine as checkable policy rules (today it is text in briefs plus code).

## Doctrine

The non-tunable guards of the vision are enforced in code across components (see
[Doctrine](../doctrine.md)); this component holds "audit that can't be turned off".

## Decisions and board

- SY-DEC-028 (multi-player: authentication, principals, acting identities, shared and personal
  credentials, two-party audit; build entries and amendments I111, I114), SY-DEC-035,
  SY-DEC-021, SY-DEC-040.
- Board: SORTYARD-317 (In Progress; #337 merged, not installed), SORTYARD-318 (In Progress; PR
  #339), SORTYARD-307, SORTYARD-319, SORTYARD-312.
