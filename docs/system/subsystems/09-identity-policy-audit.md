# Identity, policy and audit

**Checked against:** sortyard `37b8da53` (main, 2026-12-18). **Components:** [13. Policy and identity](../components/13-policy-and-identity.md), [9. API control plane](../components/09-api-control-plane.md) (its audit)
**State:** partial. Built: principals, sessions with a required second factor, two role systems, two-party audit, break-glass operator tokens (over the CLI and the API, value shown once), member and role-binding APIs, reading the event ledger (`listEvents`, `streamEvents`), first-owner bootstrap. Designed only: an automation principal, standing start authorization, session cutover, invite and identity APIs, reading the audit log.

Who is calling, what they may do, and on whose behalf; and the paper trail every write leaves.
A request carries a bearer token or a session cookie. The API turns it into a caller with a
role and an optional project scope, checks the role against the operation, and runs the
handler with two parties set: the **actor** and the accountable **on-behalf-of**. Every audited
write records both, or fails before writing. The audit log and the event ledger refuse update
and delete in the database.

## Boundary

**Inside:** principals, workspace members and their rights, acting identities, invites, owner
claims; browser sign-in adapters and sessions; API tokens (operator, filer, service account);
the role check and project scope; the decision policy's role grants for person answers; the
§3.6 policy documents; two-party attribution; `audit_log` and `event` writes; the bootstrap
declaration.

**Outside:**

| Thing | Owner |
|---|---|
| Which answers a stop takes and the workflow that applies a granted one | [05 Workflow management](05-workflow-management.md) |
| Credentials a run uses and the evidence that it used them (R2) | [02 Credential manager](02-credential-manager.md), [10 Evidence and doctrine](10-evidence-and-doctrine.md) |
| Item, backlog and ask records whose writes are audited here | [08 Task tracker](08-task-tracker.md) |
| The console's sign-in screen and its pasted break-glass token | [15 Console, concierge and views](15-console-concierge-views.md) |
| The OIDC issuer and its second factor | outside Sortyard (the deployer's identity provider) |
| Delivering audit events outward, or exporting them | [07 Notifications and connectors](07-notifications-and-connectors.md), [14 Infrastructure integrations](14-infrastructure-integrations.md) (neither built) |

## Abstractions it provides

### 1. Authentication: a token or a session becomes a caller

[`auth.authenticate`](../../../src/sortyard/api/auth.py#L740) returns a
[`Principal`](../../../src/sortyard/api/auth.py#L60) (`actor`, `role`, `workspace_id`,
`project_id`, `stage_run_id`, `break_glass`, `on_behalf_of`) or None.

| Credential | Shape | Where | Promise |
|---|---|---|---|
| Session | `sys_` token, cookie `sortyard_session` (HttpOnly, Secure, SameSite=Strict) | [`principals.start_session`](../../../src/sortyard/principals.py#L1176), [`live_session`](../../../src/sortyard/principals.py#L1316) | at most 8 hours ([`SESSION_TTL`](../../../src/sortyard/principals.py#L111)) and never past the assertion; role read from the membership at each request; a removed member's session stops at once |
| Operator token | `sy_` token, role admin, operator, viewer or filer | [`issue_operator_token`](../../../src/sortyard/api/auth.py#L222) (CLI), or an admin through [issueOperatorToken](../../../spec/openapi.json#L15834) ([`issue_operator_token_by_api`](../../../src/sortyard/api/auth.py#L275); the value is in the response only, shown once, the issue audited without it) | break-glass: refused without `--on-behalf-of` (`on_behalf_of` over the API); default 12 h; role is the binding's current role; refused while the operator is disabled |
| Filer token | as operator, role `filer` | [`renew_filer_token`](../../../src/sortyard/api/auth.py#L235) | renews itself through [renewSession](../../../spec/openapi.json#L388); the old token stays valid to its own expiry (SY-DEC-035) |
| Service-account token | `sy_` token, role conductor, build-worker, sensor, grooming-agent or notifier | [`issue_service_account_token`](../../../src/sortyard/api/auth.py#L340) via [issueServiceAccountToken](../../../spec/openapi.json#L15673) | a build-worker token is confined to one stage run, a sensor token to one project; no account may hold both `task.create` and `task.claim` (422 `create_and_claim`, [`check_combination`](../../../src/sortyard/api/auth.py#L108); also a table constraint) |

Tokens are stored only as SHA-256. [getSession](../../../spec/openapi.json#L223)
([`get_session`](../../../src/sortyard/api/handlers.py#L2693)) answers what a credential is,
with the sign-in issuer and subject for a session (used to declare a first owner).

### 2. Browser sign-in with a required second factor

Routes outside the spec: `GET /v1/auth`, `POST /v1/auth/start`, `GET /v1/auth/callback`,
`POST /v1/auth/sign-out` ([`api/signin.py`](../../../src/sortyard/api/signin.py#L96)).
Authorization-code flow with PKCE; the begun sign-in is kept server side
(`browser_sign_in`) and used once. Adapters are plugins: the entry point group
`sortyard.auth_providers` ([pyproject.toml](../../../pyproject.toml#L75)) names
[`oidc`](../../../src/sortyard/auth/oidc.py#L413) and the JWT-verifying
[`token`](../../../src/sortyard/auth/token.py#L1268) adapter, behind the
[`AuthProvider`](../../../src/sortyard/auth/ports.py#L151) port. Core's own checks
([`auth/session.py`](../../../src/sortyard/auth/session.py#L1)): an adapter that cannot assert a
second factor stops the service ([`require_capable`](../../../src/sortyard/auth/session.py#L34));
an assertion without one is refused unless the deployer's evidence rule waives it and the
assertion carries the same reason ([`accept`](../../../src/sortyard/auth/session.py#L56); owner
intent I114). The session row records which (constraint in
[0019](../../../charts/sortyard/migrations/0019_session_second_factor.sql#L13)). Per-issuer
evidence rules for Entra, Google and WorkOS are in
[`auth/evidence.py`](../../../src/sortyard/auth/evidence.py#L284).

### 3. Authorization: two role systems and one rights function

- **API roles** on the §7 matrix ([`permissions.py`](../../../src/sortyard/api/permissions.py#L20)):
  human `admin`, `operator`, `viewer`, `filer` ([`HUMAN_ROLES`](../../../src/sortyard/api/permissions.py#L20));
  agent `conductor`, `build-worker`, `sensor`, `grooming-agent`, `notifier`
  ([`AGENT_ROLES`](../../../src/sortyard/api/permissions.py#L21); `notifier` is the notification
  dispatcher's role, [07](07-notifications-and-connectors.md)). Each served operation lists its
  roles in [`_OPERATIONS`](../../../src/sortyard/api/permissions.py#L62);
  `tests/test_api_contract.py` holds it to the spec's `x-sortyard-roles`.
- **Workspace roles** `owner`, `admin`, `member`, `viewer`, with rights
  ([`ROLE_RIGHTS`](../../../src/sortyard/principals.py#L93)): `member.invite`,
  `member.change_role`, `member.remove`, `credential.shared.write`,
  `credential.personal.write`, `stage.start`, `view`. One function decides
  ([`can`](../../../src/sortyard/principals.py#L221)): membership, workspace, identity revoked,
  the right, narrowing by the identity, project scope, then per-action rules
  ([`_rule`](../../../src/sortyard/principals.py#L257): never invite above your role, an admin
  changes only member and viewer, the last owner cannot be removed or demoted).
- **The bridge:** a session acts on the matrix as
  [`SESSION_ROLES`](../../../src/sortyard/api/auth.py#L627) maps it: owner and admin as `admin`,
  member as `operator`, viewer as `viewer`.
- **Acting identities:** a session may name one in `X-Sortyard-Acting-Identity`
  ([`act_as`](../../../src/sortyard/api/auth.py#L695)). Its rights are always
  `person_rights ∩ identity_rights` ([`effective_rights`](../../../src/sortyard/principals.py#L203));
  it acts with the highest API role whose rights it holds in full.
- **Project scope:** a project-confined caller acts only in its project
  ([`in_project_scope`](../../../src/sortyard/api/handlers.py#L217),
  [`workspace_wide`](../../../src/sortyard/api/handlers.py#L226); 403 `project_scope`).
- **Where `can()` is called today:** shared credential writes
  ([api/credentials.py](../../../src/sortyard/api/credentials.py#L124)), the bound principal's
  `stage.start` when a run's credentials are resolved
  ([`_may_start`](../../../src/sortyard/credential_precedence.py#L279)), and the principal store's
  own writes. Everything else is the API role check.

### 4. Decision policy: who may give which answer

Data, not code: [`kernel/decision_policy.toml`](../../../src/sortyard/kernel/decision_policy.toml)
(35 rules), loaded by [`policy.load`](../../../src/sortyard/kernel/policy.py#L288) and pinned per
item. A rule matches on state, cause, outcome, action, request, role, finding kind and `via`.
[`grants`](../../../src/sortyard/kernel/policy.py#L114) is asked before a person's answer is
sent ([08](08-task-tracker.md#4-open-asks-and-person-answers)). The roles it knows are `operator`
and `admin` ([`ROLES`](../../../src/sortyard/kernel/policy.py#L41)), the same two that may call
[requestItemChange](../../../spec/openapi.json#L19797). A `waive` of a security or data-loss
finding is granted to admin only, and the API enforces that floor whatever the pinned policy
says.

### 5. §3.6 policy documents

[createPolicy](../../../spec/openapi.json#L9294), [proposePolicyVersion](../../../spec/openapi.json#L9540)
and the reads ([listPolicies](../../../spec/openapi.json#L9215) and the prioritization and
sequencing policy reads) store versioned, content-hashed documents
([`create_policy`](../../../src/sortyard/api/handlers.py#L1028),
[`in_policy_scope`](../../../src/sortyard/api/handlers.py#L992)). A search of `src/sortyard`
finds no code that reads the `policy` table outside these handlers: stored, not enforced.

### 6. Two-party audit

Every audited write goes through [`store.record`](../../../src/sortyard/api/store.py#L460) (one
`audit_log` entry and one ledger event with the same parties) or
[`store.audit`](../../../src/sortyard/api/store.py#L421) (audit entry only; used by
`requestItemChange`). `admitItem` and `admitBacklogEntry` record the item's `create` entry and an
`admit` Event (from and to null) with the same parties; the exit report counts it as no hand. Both call [`parties`](../../../src/sortyard/api/store.py#L309), which
raises [`EmptyParty`](../../../src/sortyard/api/store.py#L270) (500 `empty_party`) before
anything is written if either party is empty. The on-behalf-of comes from how the caller
authenticated ([`auth.on_behalf_of`](../../../src/sortyard/api/auth.py#L675)), set for the whole
request by [`store.caller`](../../../src/sortyard/api/store.py#L340):

| Caller | actor | on_behalf_of | flag |
|---|---|---|---|
| Session | the person (`kind: operator`) | the person (`kind: principal`) | |
| Session through an acting identity | the identity | the identity's person; `acting_identity_id` set | |
| Operator token issued `--on-behalf-of` | the operator account | the named human (`kind: human`) | `break_glass: true` on entry and event |
| Operator token with no `on_behalf_of` (issued before migration 0033, or by a release older than it) | the operator account | [`LEGACY_OPERATOR`](../../../src/sortyard/api/store.py#L267) | |
| Service account | the agent | [`SYSTEM_PRINCIPAL`](../../../src/sortyard/api/store.py#L263) | |
| Item workflow transition on a stage run | the run's actor | the run's bound principal, with `run_id` ([`ledger.audit_for`](../../../src/sortyard/kernel/ledger.py#L181)) | |

Four reads are audited as `action: read`, naming the resource and never its content
([`PROTECTED_READS`](../../../src/sortyard/api/routing.py#L294)): `getItem`, `getItemLog`,
`getView`, `listCredentials`. Each answered one writes, in the same transaction
([`store.audit_read`](../../../src/sortyard/api/store.py#L515)), an AuditLog `read` entry and one
ledger Event on a read stream of its own: object `{kind: protected_read, id: <kind>:<id>}` (for
example `item:<item id>`, `item_log:<item id>`, `view:<view id>`, `credentials:<workspace id>`),
transition `read`, facts `{resource: {kind, id}}` (and `break_glass` when set), refs
`audit-log:<entry id>`, and the entry's parties. It is never on the resource's own history:
every reader of an item (its timeline, its stop, its asks, its hand count) selects
`object_kind = 'item'`, so reads reach none of them. A refused read (403, 404) writes neither.
One Event per entry; nothing is coalesced. An auditor lists who read a resource in its own
workspace: resource ids are unique only within a workspace (an item is keyed by
`(workspace_id, id)`), and `sortyard.object_history` filters by object kind and id alone, so the
lookup is always scoped to the resource's workspace:
`SELECT doc FROM sortyard.object_history('protected_read', '<kind>:<id>') AS doc WHERE doc ->> 'workspace_id' = '<workspace id>'`.
The stream's object id is `<kind>:<id>` in full; the Event schema's `object.id` allows a kind of
up to 31 characters and a colon before any common id, so no resource id is cut or refused.

### 7. Bootstrap and first owner

- `sortyard-api --bootstrap FILE` applies a TOML declaration (workspace, projects, operators,
  role bindings) in one transaction as actor `system/bootstrap`; a differing existing object is
  refused, never overwritten ([`bootstrap.apply`](../../../src/sortyard/api/bootstrap.py#L194)).
- `--declare-owner WS --issuer … --email|--subject …` records a claim
  ([`declare_owner`](../../../src/sortyard/principals.py#L750)) for a workspace with no owner. A
  matching sign-in takes it by itself ([`claim_owner_on_sign_in`](../../../src/sortyard/principals.py#L987));
  a one-time code is the optional alternative. At most 5 attempts.
- [createRoleBinding](../../../spec/openapi.json#L15433)
  ([`create_role_binding`](../../../src/sortyard/api/handlers.py#L1233)) is the only served
  binding write; a project-scoped admin grants only in its project.

## Abstractions it depends on

| Contract | Provider today |
|---|---|
| An OIDC or JWT issuer that asserts a second factor in a documented claim | the deployer's identity provider, through [`auth/oidc.py`](../../../src/sortyard/auth/oidc.py#L1) or [`auth/token.py`](../../../src/sortyard/auth/token.py#L1) |
| A transactional store with row locks, advisory locks and statement triggers | Postgres, migrations [0001](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L111), [0002](../../../charts/sortyard/migrations/0002_api_tokens.sql#L16), [0017](../../../charts/sortyard/migrations/0017_principals.sql#L13); run by the chart's migration Job ([14](14-infrastructure-integrations.md)) |
| The served operation list with roles | the API router ([`routing.py`](../../../src/sortyard/api/routing.py#L87)); this subsystem owns the table, [08](08-task-tracker.md) and others own the handlers |
| A run's stored binding (who started it) | [04 Job orchestrator](04-job-orchestrator.md) and [02 Credential manager](02-credential-manager.md) (`credential_precedence`) |
| A secret holder for OIDC client secrets | the chart's Secret reference (`SORTYARD_AUTH_OIDC_CLIENT_SECRET`), [14](14-infrastructure-integrations.md) |

## Mechanics

### Data model

| Table | Migration | Notes |
|---|---|---|
| `audit_log` | [0001 L111](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L111) | append-only trigger [L122](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L122) |
| `event` (the ledger) | [0001 L658](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L658) | append-only trigger [L671](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L671); `seq` assigned by the database |
| `role_binding`, `operator`, `policy` | [0001 L491](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L491), [L391](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L391), [L406](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L406) | `doc` JSONB |
| `api_token` | [0002](../../../charts/sortyard/migrations/0002_api_tokens.sql#L16) | constraints: no create and claim, build-worker needs a stage run, sensor needs a project ([L32](../../../charts/sortyard/migrations/0002_api_tokens.sql#L32)); role set widened for `filer` by [0011](../../../charts/sortyard/migrations/0011_filer_role.sql#L6); `on_behalf_of` and `break_glass` by [0033](../../../charts/sortyard/migrations/0033_operator_token_break_glass.sql#L16); its check that every new human-role token names a human and is break-glass was dropped again by [0034](../../../charts/sortyard/migrations/0034_operator_token_check_in_the_api.sql#L14) so the release before 0033 still runs, and the rule is held in the API ([`issue_operator_token`](../../../src/sortyard/api/auth.py#L187)) until a later migration restores it |
| `principal`, `workspace_member`, `acting_identity`, `workspace_invite`, `principal_session` | [0017](../../../charts/sortyard/migrations/0017_principals.sql#L13) ([L28](../../../charts/sortyard/migrations/0017_principals.sql#L28), [L44](../../../charts/sortyard/migrations/0017_principals.sql#L44), [L63](../../../charts/sortyard/migrations/0017_principals.sql#L63), [L82](../../../charts/sortyard/migrations/0017_principals.sql#L82)) | principal kind `human` or `system`; members are humans only |
| `browser_sign_in`, `owner_claim` | [0018](../../../charts/sortyard/migrations/0018_browser_sign_in.sql#L11), [L34](../../../charts/sortyard/migrations/0018_browser_sign_in.sql#L34) | sign-in state by SHA-256; claim code by SHA-256 |
| `principal_session.second_factor_*` | [0019](../../../charts/sortyard/migrations/0019_session_second_factor.sql#L10) | asserted, or a recorded waiver |

### A request, start to audit

```mermaid
sequenceDiagram
    participant C as Client or console
    participant R as routing.dispatch
    participant A as auth
    participant H as handler
    participant S as store
    participant DB as Postgres
    C->>R: method, path, bearer or session cookie
    R->>R: match OPERATIONS, else 404
    alt cookie and not GET and no X-Sortyard-Console header
        R-->>C: 403 csrf
    end
    R->>A: authenticate token
    A->>DB: api_token or principal_session with member, locked
    A-->>R: Principal or none, none is 401
    opt X-Sortyard-Acting-Identity header
        R->>A: act_as narrows the role
    end
    R->>R: role in operation roles else 403 role, workspace matches else 403 workspace
    R->>S: caller actor, on_behalf_of, break_glass
    R->>H: run in one transaction
    H->>S: record or audit
    S->>S: parties, refuse if empty
    S->>DB: audit_log entry and event, break_glass if set
    R->>S: audit_read for getItem, getItemLog, getView, listCredentials
    S->>DB: read entry and protected_read Event
    R-->>C: answer, then after-commit work such as an item signal
```

The order is in [`_caller`](../../../src/sortyard/api/routing.py#L165): CSRF header
(in `dispatch`, [L130](../../../src/sortyard/api/routing.py#L130)), session-changed check
([L189](../../../src/sortyard/api/routing.py#L189)), acting identity
([L193](../../../src/sortyard/api/routing.py#L193)), role ([L194](../../../src/sortyard/api/routing.py#L194)),
workspace ([L203](../../../src/sortyard/api/routing.py#L203)); then `_authorized` sets the caller
context ([L252](../../../src/sortyard/api/routing.py#L252)).

### Which on-behalf-of

```mermaid
flowchart TD
    A[authenticated caller] --> B{actor kind}
    B -->|identity| C[principal of the identity]
    B -->|operator with session token id| D[the person]
    B -->|operator token| E{on_behalf_of on token}
    E -->|yes| F[named human, break_glass]
    E -->|no| G[legacy_operator]
    B -->|agent| H[system principal]
```

### Member lifecycle (store functions; change_role and remove_member also over the API)

```mermaid
stateDiagram-v2
    [*] --> invited: create_invite
    invited --> member: accept_invite with a second factor
    [*] --> owner: owner claim redeemed
    member --> member: change_role
    member --> [*]: remove_member, sessions end
    owner --> [*]: not while last owner
```

Functions: [`create_invite`](../../../src/sortyard/principals.py#L613),
[`accept_invite`](../../../src/sortyard/principals.py#L664),
[`change_role`](../../../src/sortyard/principals.py#L472),
[`remove_member`](../../../src/sortyard/principals.py#L517),
[`create_identity`](../../../src/sortyard/principals.py#L1059),
[`revoke_identity`](../../../src/sortyard/principals.py#L1118). Each is one transaction and
leaves an audit entry and event. `change_role` and `remove_member` are served by
[`api/members.py`](../../../src/sortyard/api/members.py#L67) through a person's own signed-in
session only (`session_required`, [09 Built](#built-vs-designed)).

## Intended use

- **People** sign in through the console and act as their workspace role; they may act through
  an acting identity with narrower rights.
- **Machines** (conductor, sensors, grooming agents, build workers) hold service-account tokens
  confined to a project or a stage run; their writes are on behalf of `system`.
- **Operators and the lead** use operator tokens only for bootstrap and break-glass, each naming
  the human it acts for; the CLIs `sortyard-backlog` and `sortyard` take such a token.
- **Other subsystems** call `store.record` for their writes, `principals.can` for rights
  ([02](02-credential-manager.md)), and the decision policy for answers ([05](05-workflow-management.md)).
- **Auditors** read `audit_log` and `event` with SQL in the Postgres pod; there is no API read.

## Doctrine it carries

None of R1 to R10 is this subsystem's alone. It holds the vision's invariant "evidence and
audit that can't be turned off" ([doctrine: what is not a doctrine rule](../doctrine.md#what-is-not-a-doctrine-rule)):
both parties or no write, and append-only tables. It supports
[R9. No finding is dropped](../doctrine.md#r9-no-finding-is-dropped) through the admin-only
floor on closing a grave finding, and [R2. Use is evidence, not
inference](../doctrine.md#r2-use-is-evidence-not-inference) by attributing a run's actions to
its bound principal (`run_id`).

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| No token or cookie | 401 `unauthenticated` | sign-in screen | no |
| Unknown, expired or revoked token; member removed | 401 `unauthenticated` | "Your session is no longer valid" and the sign-in screen | no |
| Cookie write without the console header | 403 `csrf` | no (the console always sends it) | no |
| Cookie now holds another person's session | 401 `session_changed` | signs out | no |
| Role not in the operation's roles | 403 `role`, naming the permitted roles | the read fails in its view | no |
| Token of another workspace | 403 `workspace` | no | no |
| Project-confined caller outside its project | 403 `project_scope` | no | no |
| Acting identity not theirs, revoked, or with no full role | 403 `identity`, `identity_revoked`, `narrowed` | no | no |
| Service-account token would hold create and claim | 422 `create_and_claim` | no | no |
| Audit write with an empty party | 500 `empty_party`, nothing written | no | no |
| Adapter cannot assert a second factor | the API does not start | sign-in unavailable | no |
| Sign-in without a second factor, or not a member | redirect to `/console/?sign_in_error=<reason>` (e.g. `second_factor_missing`, `not_a_member`, `owner_pending`) | the sign-in screen shows it | no |
| Someone tries to update or delete audit rows | the database raises `feature_not_supported` | no | no |

## Built vs designed

**Built:** sessions and the two sign-in adapters; second factor required; API and workspace
roles; acting identities (by header); two-party audit with `break_glass`; filer renewal;
bootstrap; first owner (SORTYARD-317, In Progress: the code is on main, see
[component 13](../components/13-policy-and-identity.md); **Not verified** whether it is
installed). Issuing a break-glass operator token over the API (`issueOperatorToken`, admin only,
value in the response only, shown once;
[`issue_operator_token_by_api`](../../../src/sortyard/api/auth.py#L275)). The member operations
over the API (sy-api-members-v2): listMembers, changeMemberRole and removeMember
([`src/sortyard/api/members.py`](../../../src/sortyard/api/members.py#L62)), under the principals
store's rules; a change only by a person's own session (an operator or break-glass token is
refused, `session_required`, [`members.py`](../../../src/sortyard/api/members.py#L56)). The
role-binding reads and token revoke (sy-api-role-bindings-v2): listRoleBindings,
listRoleBindingTokens and revokeToken
([`src/sortyard/api/tokens.py`](../../../src/sortyard/api/tokens.py)).

**Not built or not served:**

- **Reading the audit log:** [listAuditLog](../../../spec/openapi.json#L7830),
  [getAuditLogEntry](../../../spec/openapi.json#L7918), [getEvent](../../../spec/openapi.json#L7460)
  (design, not served). The **event ledger** reads are served:
  [listEvents](../../../spec/openapi.json#L7144) and [streamEvents](../../../spec/openapi.json#L7296)
  ([`events.py`](../../../src/sortyard/api/events.py#L163), admin, operator, viewer, conductor and
  notifier), followed by the workspace's members, the conductor and the notification dispatcher.
- **Invites and acting identities over the API:** [createInvite](../../../spec/openapi.json#L22697), [acceptInvite](../../../spec/openapi.json#L22780),
  [listActingIdentities](../../../spec/openapi.json#L22857),
  [createActingIdentity](../../../spec/openapi.json#L22918),
  [revokeActingIdentity](../../../spec/openapi.json#L23029) (design, not served). The store
  functions exist.
- **Role binding read, update, delete:** [getRoleBinding](../../../spec/openapi.json#L15511), [updateRoleBinding](../../../spec/openapi.json#L15562),
  [deleteRoleBinding](../../../spec/openapi.json#L15622) (design, not served). `listRoleBindings`,
  `listRoleBindingTokens` (a binding's live tokens: id, kind, issued, expires, break-glass, on
  whose behalf; never the token or its hash) and `revokeToken` (an admin's; audited, refused on
  the token's next request) are served by [`sortyard.api.tokens`](../../../src/sortyard/api/tokens.py).
- **SORTYARD-307** `sy-automation-principal` (Backlog): automation acts as its own principal,
  never as the owner. Today machine writes are on behalf of `system`, and automation that needs
  a human role uses an operator token on behalf of a human. Whether a separate principal is still
  wanted after #337 is an owner decision ([component 13](../components/13-policy-and-identity.md)).
  The concierge design depends on it ([15](15-console-concierge-views.md)).
- **SORTYARD-318** `sy-standing-start-authorization` (In Progress): PR #339, not on main (a
  search of `src/sortyard` finds no standing-authorization code).
- **SORTYARD-319** `sy-session-cutover` (Backlog): human operator tokens are still accepted, and
  sessions still map onto the §7 roles ([`SESSION_ROLES`](../../../src/sortyard/api/auth.py#L627)).
- **SORTYARD-312** `sy-usage-identity` (Backlog): usage attributed to principal and acting
  identity. **SORTYARD-290** `sy-operator-drain` (Backlog): an audited drain.
- **Gaps in audit coverage:** reads other than the four are not audited; starting and revoking a
  browser session leave no audit entry (no `store.record` call in
  [`start_session`](../../../src/sortyard/principals.py#L1176),
  [`revoke_session`](../../../src/sortyard/principals.py#L1362) or `api/signin.py`); starting and
  cancelling a subscription sign-in are not audited ([component 9](../components/09-api-control-plane.md)).
  `requestItemChange` writes an audit entry without a matching API ledger event
  (the item workflow writes its own events). **Not verified:** that every other served write
  audits.
- **§3.6 policies** are stored, not enforced (above).

## Standing alone

As a separate service this would be an identity and audit layer for an API. It could expose:
sign-in through any OIDC or JWT issuer with a mandatory second factor; sessions bound to live
membership; one rights function over workspace roles, narrowed by acting identities and
project scope; scoped machine tokens with a refused toxic pair; break-glass tokens that name a
human; and an append-only, two-party audit sink that refuses an unattributed write. It would
need from outside: an identity provider that documents its second-factor claim; a Postgres (or
a store with row locks and statement triggers); and a host API that declares each operation's
roles and calls the audit sink inside its transaction. The decision policy is the one piece
tied to Sortyard's workflow; it would stay with [05](05-workflow-management.md).
