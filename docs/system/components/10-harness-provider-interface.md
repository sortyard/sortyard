# 10. Harness provider interface

**Checked against:** sortyard `682891c3` (2026-12-12). **State:** partial. Deep dives:
[credential manager](../subsystems/02-credential-manager.md),
[model-provider gateway](../subsystems/01-model-provider-gateway.md),
[budget and capacity](../subsystems/11-budget-and-capacity.md).

## What it owns

Which model credential a job uses: credential slots and their values, sign-in flows for
subscriptions, shared and personal credentials, precedence and per-run resolution, how the
credential reaches the Job, and the evidence that it was used.

## Surface

- **Slot kinds** ([`secrets/slots.py`](../../../src/sortyard/secrets/slots.py)):

  | Kind | What | Key in the Job |
  |---|---|---|
  | `byos/claude` | Claude subscription | `CLAUDE_CODE_OAUTH_TOKEN` |
  | `byos/codex` | ChatGPT subscription for Codex | `auth.json` (mounted file) |
  | `byok/anthropic` | Anthropic API key | `ANTHROPIC_API_KEY` |
  | `byok/openai` | OpenAI API key | `OPENAI_API_KEY` |

- **API:** `listCredentials`, `setCredential`, `removeCredential`
  ([`api/credentials.py`](../../../src/sortyard/api/credentials.py)); `listSubscriptions` and the Claude and Codex sign-in operations
  (start, poll, submit, cancel; [`api/subscriptions.py`](../../../src/sortyard/api/subscriptions.py)); personal credentials and stage or
  item credential settings ([`api/model_credentials.py`](../../../src/sortyard/api/model_credentials.py)); `getProviderConfig`,
  `updateProviderConfig`. Console: Settings › Providers, Subscriptions, API keys (write-only).
- **Tables:** `credential_slot`, `credential_value` (0032), `model_credential`,
  `credential_setting`, `run_binding` (0029), `sign_in_flow`, `credential_status`,
  `credential_capacity`, `provider_config`.
- **Storage:** each value is its own immutable Secret `sortyard-credential-v-<digest>` in the
  `sortyard-credentials` namespace, labelled `sortyard.io/credential`. The store is bound to one
  workspace (`SORTYARD_CREDENTIAL_WORKSPACE`); without it the credential API answers 503.

## How it works today

- **Precedence** ([`resolve`](../../../src/sortyard/credential_precedence.py#L300)): stage pin, else item pin, else
  personal, else workspace, else none. An unusable pin never falls through; it stops the run with
  a reason. Runs are bound to the principal they act for; the kernel's pool offers unbound runs a
  slot, revision and scope, never a value ([`services/credential_pool.py`](../../../src/sortyard/services/credential_pool.py)).
- **Binding enforced for bound runs:** the kernel hands each stay's resolved run to the launcher
  ([`resolved_run`](../../../src/sortyard/services/kernel.py#L432)), and the launcher makes a Job only on
  that run's credential ([`_on_run`](../../../src/sortyard/lane/worker.py#L1878)). A run resolved to none
  or to a pin it may not use, a credential no longer stored or no longer the run's, a kind the
  stage's provider template does not run on, or a deployment with no credential pool makes no
  Job; a run whose credential is out of capacity waits for it and never moves to another. A stay
  with no bound run (no principal took the action) still runs on the pool's choice.
- **Sign-in:** Codex by device code over HTTP ([`services/codex_auth.py`](../../../src/sortyard/services/codex_auth.py)); Claude by
  `claude setup-token` in a terminal Job ([`services/claude_signin.py`](../../../src/sortyard/services/claude_signin.py), started by the kernel's
  [`services/sign_in_launcher.py`](../../../src/sortyard/services/sign_in_launcher.py)), staged and stored by compare-and-set.
- **Fenced writes (R3)** in [`secrets/revision.py`](../../../src/sortyard/secrets/revision.py): one monotonic revision per slot; a write
  with any other revision is refused; a delete leaves a tombstone.
- **Into the Job (R1, R3):** at launch the Job gets its own immutable copy of the value object
  the credential was chosen on ([created immutable](../../../src/sortyard/lane/jobs.py#L455)), so a
  later rotation does not change it; the agent's environment is built in one place and drops
  every other model-credential source. The seal check
  ([`_check_seal`](../../../src/sortyard/services/worker.py#L315)) applies only to choices made by an
  earlier release: current offers carry no seal
  ([`_offer`](../../../src/sortyard/services/credential_pool.py#L182)).
- **Use evidence (R2):** the witness seals the use before the agent starts; the kernel records
  one audit `use` per attempt ([`record_credential_use`](../../../src/sortyard/credential_precedence.py#L1451)).
- **Rotation:** on Pegasus the Codex keeper CronJob rotates the review login
  ([Operations](../operations.md#what-runs-on-pegasus)).

## Built versus vision

Built: slots, fencing, sign-in, precedence, use evidence, and a bound run's Job running only on
its resolved credential. Not built:

- no budget awareness ([15](15-budget-and-capacity.md));
- providers are two vendors, each tied to one harness; no gateway endpoints and no
  harness-to-provider compatibility map (SORTYARD-337 `sy-provider-kinds`);
- every run bound: stays with no bound run still run on the pool's choice. Binding every run is
  the intended policy. PR #339 (SORTYARD-318, deliberately not merged) adds standing start
  authorization, a per-run `enforced` flag and an opt-in scheduler gate for unattended starts,
  both off by default, so legacy unbound runs keep running as today.

Stale text elsewhere: SY-DEC-031 says Jobs read `sortyard-credential-<kind>` by reference and
never copy it; under R3 they get an immutable copy. Migration 0009's header says workers do not
read `provider_config`; the kernel now does.

## Doctrine

R1, R2, R3 are held here. See [Doctrine](../doctrine.md).

## Decisions and board

- SY-DEC-028 (3) (shared and personal credentials), SY-DEC-031, SY-DEC-033, SY-DEC-035.
- Board: SORTYARD-285 (#338, merged, not installed), SORTYARD-292 (Role narrowed, done),
  SORTYARD-318, SORTYARD-337.
