# 15. Budget and capacity

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** capacity back-pressure only;
budgets not built.

## What it should own

Quota-aware scheduling across subscriptions and keys: usage and spend per provider and job
class, budgets, rate limits, slowing down before a limit, warning before a weekly limit.

## What exists today

Only reactive handling of a credential that ran out of quota.

- **Surface:** table `credential_capacity` (slot, marker, until); `capacity: {state: ok|exhausted,
  until}` on `listCredentials` and `listSubscriptions` (shown in Settings › API keys and
  Subscriptions); the need `model-capacity`; one escalation event per lane episode.
- **How it works:**
  1. The agent exits 75 with a reset time. The worker reports a capacity outcome.
  2. The launcher marks that credential exhausted until the reset
     ([`_failover`](../../../src/sortyard/lane/worker.py#L2473), [`secrets/capacity.py`](../../../src/sortyard/secrets/capacity.py)). The mark is tied to the
     value's write marker, so writing a new value ends it.
  3. If another credential of a usable kind is free, the same dispatch reruns at once as
     `<job>-f<n>` (up to 16).
  4. If none is, the item waits on `model-capacity` until the earliest reset plus 5 minutes
     (1 hour if no reset was given, at most 7 days), then preflights again
     ([`capacity_wait`](../../../src/sortyard/kernel/preflight.py#L66)).
- **Usage data** exists only as agent stats per Job (input, output and cache tokens, turns,
  tool calls) in `trace_job` and on trace spans ([4](04-synthetics.md)). There is no usage
  table, no price table and no budget object.

## Built versus vision

The vision's "Not yet" is accurate for budgets. SY-DEC-029 (usage per stay priced from a data
file; a spent budget pauses dispatch) is a decision record that changed no code. Usage limits
are still hit without warning.

## Decisions and board

- SY-DEC-017 (capacity parks the item until the reset), SY-DEC-031 (capacity per credential),
  SY-DEC-029 (usage and budgets, not built).
- Board: SORTYARD-308 `sy-budget-api`, SORTYARD-309 `sy-budget-need`, SORTYARD-310
  `sy-usage-capture`, SORTYARD-311 `sy-usage-api`, SORTYARD-312 `sy-usage-identity`,
  SORTYARD-313 `sy-console-usage`, SORTYARD-337 `sy-provider-kinds` (gateways measure usage in
  one place).
