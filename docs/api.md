# API service

`sortyard-api` is the only door (design §4). Under `/v1/workspaces/{workspace_id}/` it serves
the surface of [`spec/openapi.json`](../spec/openapi.json): tasks (create, groom, ready,
claim, advance, hand back, block/unblock, cancel, requeue, per-task DecisionLog), lanes,
policy read paths (policies, prioritization and sequencing policies, with their versions) and
policy edits, the DecisionLog, decisions, a build worker's context-packet read and result
submit, findings, the Integrator instruction, role bindings and service-account tokens. It also
runs a prompt as an ad-hoc job (`createAdhocJob`, `POST .../adhoc-jobs {"project_id": ...,
"lane": ..., "prompt": ...}`, admin and operator): the prompt is admitted as a non-code item,
with no item spec to write, on a project whose state table has the non-code stage; its
reviewed report is read with `getItem` (`spec.deliverable.text`), and no pull request is made.
After a 503 the same request posted again finishes the job that may have started, or is refused
(409) if the installation now starts workflows with other markers; it never starts a second.
What each project used in a period is read with `getUsage` (`GET .../usage?from=&to=&project_id=`;
admin, operator and viewer): per project and stage, the Jobs, time, turns and tokens of the stays
that ended in it, and how many of those stays had no stats. The
routed operations and the roles allowed on each are `sortyard.api.permissions.OPERATIONS`,
held to the spec's `x-sortyard-roles` by `tests/test_api_contract.py`, which also runs every
operation against the spec's status codes and response schemas.

A call says who makes it in one of two ways:

- **A bearer token**: `Authorization: Bearer <token>`, for agents, scripts and the command line.
  It is one of the tokens listed below, or a signed-in person's `sys_` session token.
- **The console's session cookie**: a person who signs in to the console
  ([Signing in to the console](operators.md#signing-in-to-the-console)) holds their session as
  the HttpOnly cookie `sortyard_session`, which the API takes when a call has no bearer token.
  Such a call, unless it is a `GET`, must also carry the header `X-Sortyard-Console` with the id
  of the principal whose session it is, as `GET /v1/session` names it: without the header it is
  refused with 403 (`csrf`), and with another principal's id with 401 (`session_changed`).

Either way the caller has one role in one workspace, and the operation's allowed roles apply.
The tokens are stored only as SHA-256 hashes (`sortyard.api_token`, migration 0002) and are
confined to one workspace:

- **Service accounts** (§7): an admin issues a token for an `agent-service-account`
  RoleBinding with `POST .../role-bindings/{id}/tokens {"agent_role": ...}`. A `build-worker`
  token names its `stage_run_id` and reaches only that stage run's context packet and result
  (once); a `sensor` token names its `project_id` and files findings and `origin: sensor`
  tasks there only; a `grooming-agent` token creates and grooms (`origin: grooming`), never
  claims or merges; only the `conductor` claims, advances, hands back or instructs the
  Integrator; only operator accounts edit policies and lanes or answer decisions. A token is
  refused (422 `create_and_claim`) if it — together with the service account's other live
  tokens — would both create and claim tasks; the table refuses such a row too.
- **Operators** (bootstrap and break-glass): an operator credential is
  printed by `sortyard-api --issue-operator-token <role-binding-id> --on-behalf-of <human>`
  (admin/operator/viewer/filer bindings; the binding's current role applies on every call), e.g.
  `kubectl exec deployment/sortyard-api -- sortyard-api --issue-operator-token rb-admin
  --on-behalf-of jo`. An operator token is a break-glass credential, so `--on-behalf-of`, naming
  the accountable human the token is issued for, is **required** (SY-DEC-028 (4).3): one without
  it is refused at issue. The token is flagged `break_glass`, so every AuditLog entry and ledger
  Event of an action it takes carries both it and that human as `on_behalf_of`
  (`sortyard auth whoami` prints the identity a caller authenticated as). A service account gets
  its token from `issueServiceAccountToken` instead and takes no `--on-behalf-of`. The binding
  comes from `sortyard-api --bootstrap` ([First operator](operators.md#first-operator)).
  A `filer` binding is for an agent that files ad-hoc work: its token creates backlog entries
  and reads backlog entries, items and timelines (in its project, if the binding is
  project-scoped), nothing else. It renews itself with `POST /v1/session/renew` (`renewSession`):
  a fresh token of the same binding; the presented one is not revoked and stays valid until its own expiry (SY-DEC-035), because copies of one token are shared through the credential store.
- **Acting identities** (an agent acting for a person): made, given a token and revoked from the
  API pod, each run printing one line:

  ```sh
  # Prints the new identity's id. Its rights are a subset of the principal's; wider is refused.
  sortyard-api --create-identity build-agent --principal <principal-id> --kind agent \
    --rights view,stage.start,credential.personal.write
  sortyard-api --issue-identity-token <identity-id> --ttl 3600
  sortyard-api --revoke-identity <identity-id>   # its tokens are refused from the next request
  ```

  An identity acts over the API with the highest role all of whose rights it holds: `view` alone
  reads; the three rights above also admit items; `stage.start` alone reaches nothing. The
  principal must be a member of exactly one workspace. The AuditLog entry of a create or a revoke
  names the command as actor (`system/sortyard-api-create-identity`,
  `system/sortyard-api-revoke-identity`) and the principal as `on_behalf_of`, and is flagged
  `break_glass`.

Every mutation writes an AuditLog entry and a ledger event.
