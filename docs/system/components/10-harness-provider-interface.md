# 10. Harness provider interface

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** partial.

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
- **Sign-in:** Codex by device code over HTTP ([`services/codex_auth.py`](../../../src/sortyard/services/codex_auth.py)); Claude by
  `claude setup-token` in a terminal Job ([`services/claude_signin.py`](../../../src/sortyard/services/claude_signin.py), started by the kernel's
  [`services/sign_in_launcher.py`](../../../src/sortyard/services/sign_in_launcher.py)), staged and stored by compare-and-set.
- **Fenced writes (R3)** in [`secrets/revision.py`](../../../src/sortyard/secrets/revision.py): one monotonic revision per slot; a write
  with any other revision is refused; a delete leaves a tombstone.
- **Into the Job (R1):** the Job gets its own immutable copy of the chosen value and refuses to
  run if the seal does not match; the agent's environment is built in one place and drops every
  other model-credential source.
- **Use evidence (R2):** the witness seals the use before the agent starts; the kernel records
  one audit `use` per attempt ([`record_credential_use`](../../../src/sortyard/credential_precedence.py#L1451)).
- **Rotation:** on Pegasus the Codex keeper CronJob rotates the review login
  ([Operations](../operations.md#what-runs-on-pegasus)).

## Built versus vision

Built: slots, fencing, sign-in, precedence, use evidence. Not built:

- no budget awareness ([15](15-budget-and-capacity.md));
- providers are two vendors, each tied to one harness; no gateway endpoints and no
  harness-to-provider compatibility map (SORTYARD-337 `sy-provider-kinds`);
- the run binding is resolved but not enforced; enforcement and standing start authorization
  are PR #339, deliberately not merged (SORTYARD-318).

Stale text elsewhere: SY-DEC-031 says Jobs read `sortyard-credential-<kind>` by reference and
never copy it; under R3 they get an immutable copy. Migration 0009's header says workers do not
read `provider_config`; the kernel now does.

## Doctrine

R1, R2, R3 are held here. See [Doctrine](../doctrine.md).

## Decisions and board

- SY-DEC-028 (3) (shared and personal credentials), SY-DEC-031, SY-DEC-033, SY-DEC-035.
- Board: SORTYARD-285 (#338, merged, not installed), SORTYARD-292 (Role narrowed, done),
  SORTYARD-318, SORTYARD-337.
