# 9. API control plane

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** built; most of the spec is
not yet served.

## What it owns

The single front door for every action and every read, by people, agents and the console:
routing, authentication, the role check, the workspace check, one transaction per request,
two-party audit of writes, and the bootstrap and token CLI.

## Surface

- **Contract:** [`spec/openapi.json`](../../../spec/openapi.json), version `0.1.0-phase0`, **245 operations, of which 94 are
  served.** The other 151 are marked `x-sortyard-status: design` and answer 404. The served set
  is exactly `OPERATIONS` in [`api/permissions.py`](../../../src/sortyard/api/permissions.py), held to the spec by
  `tests/test_api_contract.py`. **Read the spec with this in mind:** an operation there is not
  necessarily live.
- **Served, by area:** sessions and settings (providers, credentials, subscriptions and
  sign-in, definitions, views, role binding create, service-account tokens); work (items,
  backlog, runs, findings, logs, timeline, throughput, asks, requests, the older Task and
  Decision model); policies (reads, create, propose); lanes (the older document store);
  evidence (decision logs, `createAlert`); pipeline (stage-run context packet and result).
- **Not served (design):** installations, workspaces, projects and repos CRUD; members,
  invites and acting identities; role binding read/update/delete; **`listAuditLog`,
  `getAuditLogEntry`, `listEvents`, `getEvent`, `streamEvents`**; evals; context recipes;
  extensions; escalations and self-heals.
- **Routes outside the spec:** `/healthz`, `/readyz`, `/v1/info`, and browser sign-in
  `/v1/auth`, `/v1/auth/start`, `/v1/auth/callback`, `/v1/auth/sign-out`, `/v1/session/extend`. The
  console bundle is served from the same process.
- **Tables:** `audit_log` and `event` (append-only by trigger), `api_token`.
- **CLIs:** `sortyard-api` (`--bootstrap FILE`, `--issue-operator-token BINDING --on-behalf-of
  HUMAN [--ttl]`, `--declare-owner WS …`), `sortyard` (`logs ITEM`, `auth whoami`),
  `sortyard-backlog`.

## How it works today

1. **Route** against `OPERATIONS` ([`api/routing.py`](../../../src/sortyard/api/routing.py)); no match is 404.
2. **Authenticate:** a bearer token, else the session cookie. A cookie request that is not a GET
   must carry the console header (403 `csrf` otherwise).
3. **Act as** an acting identity if the header names one (sessions only).
4. **Role:** the caller's role must be in the operation's roles (403 `role`); the token's
   workspace must match (403).
5. **Run** the handler inside one transaction with the caller's parties set.
6. **Audit:** writes call `store.record` (directly or through a helper), which writes one
   `audit_log` entry and one ledger event naming the actor, on-behalf-of, acting identity and run, and `break_glass: true` for an
   operator token. A write with an empty party fails before writing. Four protected reads are
   audited too (`getItem`, `getItemLog`, `getView`, `listCredentials`); other reads are not.
7. **Bootstrap** ([`api/bootstrap.py`](../../../src/sortyard/api/bootstrap.py)) applies a TOML declaration (workspace, projects,
   operators, role bindings) in one transaction as `system/bootstrap`; a differing existing
   object is refused, never overwritten.
8. **First owner** (#337): `--declare-owner` records a claim that a matching signed-in person
   takes by signing in, or by a one-time code.
9. **Operator tokens** are break-glass: `--on-behalf-of` a named human is required, and a
   the API refuses a token without it ([`issue_operator_token`](../../../src/sortyard/api/auth.py#L187)). Migration 0033's
   database check was dropped by 0034 so the release before still runs; a later migration restores it. Default lifetime 12 h.

## Built versus vision

The vision: "the single front door for every action and every read; OpenAPI; audit of every
call." Today:

- the front door is real, but only 94 of 245 specified operations are served;
- **the audit log and the event ledger cannot be read over the API**; read them with SQL in the
  Postgres pod;
- audit covers writes and four reads, not every call, and not every write: starting and
  cancelling a Claude or Codex sign-in changes `sign_in_flow` with no audit entry (only the
  completed sign-in's credential write is audited; [`api/subscriptions.py`](../../../src/sortyard/api/subscriptions.py#L285)).
  **Not verified:** that every other one of the 45 served writes audits;
- there is no job-definition or trigger surface (SORTYARD-334).

## Doctrine

None of R1–R10 directly. The invariant "evidence and audit that can't be turned off" is held
here for audited writes: both parties named or the write fails, and append-only tables.

## Decisions and board

- SY-DEC-021 (project scope), SY-DEC-028 (principals, two-party audit), SY-DEC-033, SY-DEC-035
  (a renewal does not revoke the token it renews), SY-DEC-036 (one API; design-status
  operations).
- Board: SORTYARD-317 (first owner, #337, merged, not installed), SORTYARD-334.
